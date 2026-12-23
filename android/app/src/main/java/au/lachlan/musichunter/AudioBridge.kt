package au.lachlan.musichunter

import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.webkit.JavascriptInterface
import android.webkit.WebView
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.ForwardingPlayer
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.PlaybackException
import androidx.media3.common.PlaybackParameters
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.database.StandaloneDatabaseProvider
import androidx.media3.datasource.DataSpec
import androidx.media3.datasource.DefaultDataSource
import androidx.media3.datasource.DefaultHttpDataSource
import androidx.media3.datasource.HttpDataSource
import androidx.media3.datasource.cache.CacheDataSource
import androidx.media3.datasource.cache.CacheWriter
import androidx.media3.datasource.cache.LeastRecentlyUsedCacheEvictor
import androidx.media3.datasource.cache.SimpleCache
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.audio.DefaultAudioSink
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.exoplayer.upstream.DefaultLoadErrorHandlingPolicy
import androidx.media3.exoplayer.upstream.LoadErrorHandlingPolicy
import org.json.JSONObject
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.sin

/**
 * The native player behind the one-page app (SPEC.md §20.3; web/src/core/native.ts). The page says what plays now
 * (`load`) and what's next (`setNext`); the player goes straight on to the next song when one ends, without waiting
 * for the page (with the screen off the page can be slow to hear about it, #72), and tells the page, which confirms
 * it. Songs the page expects next are fetched ahead into a cache on the phone, so they start at once.
 *
 * Each song is queued with a stretch of silence behind it: if nothing is next, the player moves on to the silence and
 * stays "playing" while the page asks the Pi what comes next. A player that had stopped could lose its place in the
 * foreground, and Android doesn't let an app in the background get it back.
 *
 * My own sets (§20.15, app 0.5.6): the page also says how the song playing mixes into the next (`setMix`). A second
 * player starts the next song on this one's beat at the out point, at the speed that keeps it there, the two fade, and
 * at the overlap's end the second player becomes the one playing (the notification follows it). Done here, so it
 * carries on with the screen off.
 */
@UnstableApi
class AudioBridge(private val app: App) {
    private val main = Handler(Looper.getMainLooper())

    /** Songs fetched ahead (and everything streamed), kept on the phone; emptied at each start, since a song's file on
     *  the Pi can change under the same address (a better copy, an extended mix). */
    private val cache: SimpleCache = java.io.File(app.cacheDir, "audio").let { dir ->
        dir.deleteRecursively()
        SimpleCache(dir, LeastRecentlyUsedCacheEvictor(400L * 1024 * 1024), StandaloneDatabaseProvider(app))
    }
    private val cached = CacheDataSource.Factory().setCache(cache)
        .setUpstreamDataSourceFactory(DefaultHttpDataSource.Factory().setAllowCrossProtocolRedirects(true))
        .setFlags(CacheDataSource.FLAG_IGNORE_CACHE_ON_ERROR)
    private val preloader = java.util.concurrent.Executors.newSingleThreadExecutor()
    private val preloading = HashMap<String, CacheWriter>()

    private val attributes = AudioAttributes.Builder().setUsage(C.USAGE_MEDIA).setContentType(C.AUDIO_CONTENT_TYPE_MUSIC).build()

    /** Two players, each with its own live EQ (the page sets it: 0.5.2): the one playing, and the one a mix brings the
     *  next song in on (§20.15). They swap at the end of each mix. Only the one playing holds the audio focus. */
    private val eqs = mapOf<ExoPlayer, EqProcessor>().toMutableMap()
    private fun build(focus: Boolean): ExoPlayer {
        val processor = EqProcessor()
        val renderers = object : DefaultRenderersFactory(app) {
            override fun buildAudioSink(context: android.content.Context, enableFloatOutput: Boolean,
                                        enableAudioTrackPlaybackParams: Boolean): AudioSink =
                DefaultAudioSink.Builder(context).setAudioProcessors(arrayOf(processor))
                    .setEnableAudioTrackPlaybackParams(enableAudioTrackPlaybackParams).build()
        }
        val p = ExoPlayer.Builder(app, renderers)
            .setAudioAttributes(attributes, focus)
            .setHandleAudioBecomingNoisy(true)
            .setWakeMode(C.WAKE_MODE_NETWORK)
            .setMediaSourceFactory(DefaultMediaSourceFactory(DefaultDataSource.Factory(app, cached))   // http: through the cache
                .setLoadErrorHandlingPolicy(NetworkRetries()))
            .build()
        eqs[p] = processor
        return p
    }

    /** The player playing now. */
    var exo: ExoPlayer = build(true)
        private set
    private var spare: ExoPlayer = build(false)
    private val eq get() = eqs[exo]!!

    /** The page; it hears the player's events. */
    var web: WebView? = null
    private var metadata = MediaMetadata.EMPTY
    private var announced = false          // loaded sent for this song
    private var endedSent = false
    private var nextUrl: String? = null    // what the page says comes next (queued behind the song)
    private var nextMeta: MediaMetadata = MediaMetadata.EMPTY
    var pageVisible = true

    /** Find music's − / + for the notification: null when the music isn't Find music, else 0 (neither chosen), 1 (−)
     *  or 3 (+). */
    var votes: Int? = null
        private set
    var onVotes: () -> Unit = {}
    fun setVotes(v: Int?) {
        if (votes == v) return
        votes = v
        onVotes()
    }

    /** A DJ set's own file is playing: the notification shows back / forward this many seconds (0: none; #91). */
    var skip: Int = 0
        private set
    fun setSkip(seconds: Int) {
        if (skip == seconds) return
        skip = seconds
        onVotes()
    }
    /** Back or forward in the song playing, done here so it works with the screen off. */
    fun skipBy(ms: Long) {
        if (onSilence() || exo.mediaItemCount == 0) return
        val end = exo.duration.takeIf { it > 0 } ?: Long.MAX_VALUE
        seek((exo.currentPosition + ms).coerceIn(0, (end - 1000).coerceAtLeast(0)))
    }

    val hasTrack get() = exo.mediaItemCount > 0

    /** What the notification and lock screen control: next, previous and − / + go to the page. A new one when the
     *  players swap at the end of a mix (the service hands it to its session: `onSwap`). */
    var sessionPlayer: Player = forwarding(exo)
        private set
    var onSwap: (Player) -> Unit = {}

    private fun forwarding(p: ExoPlayer): Player = object : ForwardingPlayer(p) {
        private val extra = listOf(
            Player.COMMAND_SEEK_TO_NEXT, Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM,
            Player.COMMAND_SEEK_TO_PREVIOUS, Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM,
        )
        override fun getAvailableCommands(): Player.Commands =
            super.getAvailableCommands().buildUpon().addAll(*extra.toIntArray()).build()
        override fun isCommandAvailable(command: Int) = command in extra || super.isCommandAvailable(command)
        override fun hasNextMediaItem() = true
        override fun hasPreviousMediaItem() = true
        override fun seekToNext() = action("nexttrack")
        override fun seekToNextMediaItem() = action("nexttrack")
        override fun seekToPrevious() = action("previoustrack")
        override fun seekToPreviousMediaItem() = action("previoustrack")
        // (through the bridge, so a mix under way pauses, plays and seeks with it)
        override fun play() = this@AudioBridge.play()
        override fun pause() = this@AudioBridge.pause()
        override fun seekTo(positionMs: Long) = this@AudioBridge.seek(positionMs)
    }

    init {
        listOf(exo, spare).forEach { listen(it) }
        tick()
    }

    /** Each player's events reach the page only while it's the one playing. */
    private fun listen(p: ExoPlayer) {
        p.addListener(object : Player.Listener {
            override fun onPlaybackStateChanged(state: Int) {
                if (p !== exo || onSilence()) return
                when (state) {
                    Player.STATE_READY -> announce()
                    Player.STATE_BUFFERING -> if (exo.playWhenReady) emit("waiting")
                }
            }
            override fun onIsPlayingChanged(isPlaying: Boolean) {
                if (p !== exo) return
                if (onSilence()) {             // (paused while the page is loading a failed song again)
                    if (failedAt != null && !exo.playWhenReady) emit("pause")
                    return
                }
                if (isPlaying) { announce(); emit("playing") }
                else if (!exo.playWhenReady) emit("pause")
            }
            override fun onMediaItemTransition(item: MediaItem?, reason: Int) {
                if (p !== exo) return
                if (mixing && item?.mediaId != "track") { finishMix(); return }    // (it ran out during the overlap)
                if (item?.mediaId == SILENCE && !endedSent) { endedSent = true; emit("ended") }
                if (item?.mediaId == NEXT) advance()
            }
            override fun onPlayerError(error: PlaybackException) {
                if (p !== exo) { cancelMix(); return }      // (the next song couldn't start: no mix, it just follows)
                // (the server's answer too, so the logs say why: feedback #127, "ERROR_CODE_IO_BAD_HTTP_STATUS")
                var c: Throwable? = error.cause
                var detail = ""
                while (c != null) {
                    if (c is androidx.media3.datasource.HttpDataSource.InvalidResponseCodeException) {
                        detail = " ${c.responseCode} ${c.dataSpec.uri.path} @${c.dataSpec.position}"
                        break
                    }
                    c = c.cause
                }
                if (detail.isEmpty()) error.cause?.let { detail = " $it".take(120) }
                if (!onSilence()) holdOn()
                js("error", JSONObject().put("message", error.errorCodeName + detail))
            }
        })
    }

    private var failedAt: Long? = null     // the song stopped on an error here; the page loads it again

    /** The song failed: the page loads it again until it plays (thread #127), and until then the player goes on to the
     *  silence behind it. One that had stopped would lose its place in the foreground, and with the screen off Android
     *  wouldn't let it start again. */
    private fun holdOn() {
        failedAt = exo.currentPosition
        val last = exo.mediaItemCount - 1
        if (!exo.playWhenReady || last < 0 || exo.getMediaItemAt(last).mediaId != SILENCE) return
        endedSent = true                       // (it hasn't ended)
        exo.seekTo(last, 0)
        exo.prepare()
    }

    private fun onSilence() = exo.currentMediaItem?.mediaId == SILENCE

    /** The song ended and the player went on to the next one by itself: the page is told, and confirms it. */
    private fun advance() {
        val url = nextUrl ?: return
        nextUrl = null
        metadata = nextMeta
        eq.settings = EqProcessor.Settings()    // (the last song's live EQ isn't this one's: the page sets its own)
        main.post {
            if (exo.currentMediaItemIndex > 0) exo.removeMediaItems(0, exo.currentMediaItemIndex)
            val last = exo.mediaItemCount - 1
            if (last >= 0 && exo.getMediaItemAt(last).mediaId == SILENCE)
                exo.replaceMediaItem(last, exo.getMediaItemAt(last).buildUpon().setMediaMetadata(metadata).build())
        }
        announced = false; endedSent = false
        js("advanced", JSONObject().put("url", url))
    }

    /** Fetch a song into the phone's cache now. */
    fun preload(url: String) {
        if (!url.startsWith("http") || app.offline.localAudio(url) != null) return
        synchronized(preloading) {
            if (url in preloading) return
            while (preloading.size >= 2) preloading.remove(preloading.keys.first())?.cancel()   // the older ones
        }
        preloader.execute {
            val w = CacheWriter(cached.createDataSourceForDownloading(), DataSpec(Uri.parse(url)), null, null)
            synchronized(preloading) { preloading[url] = w }
            try { w.cache() } catch (e: Exception) { /* only a speed-up */ }
            finally { synchronized(preloading) { if (preloading[url] === w) preloading.remove(url) } }
        }
    }

    private fun announce() {
        if (!announced && exo.duration != C.TIME_UNSET) { announced = true; emit("loaded") }
    }

    /** Position updates; less often with the screen off, since nobody's watching. */
    private fun tick() {
        if (exo.isPlaying && !onSilence()) emit("time")
        main.postDelayed({ tick() }, if (pageVisible) 250 else 1000)
    }

    private fun state(): JSONObject = JSONObject().apply {
        if (!onSilence()) {
            put("t", exo.currentPosition / 1000.0)
            if (exo.duration != C.TIME_UNSET) put("d", exo.duration / 1000.0)
        }
    }

    private fun emit(type: String) = js(type, state())
    fun action(name: String) = js("action", JSONObject().put("name", name))
    private fun js(type: String, data: JSONObject) {
        main.post { web?.evaluateJavascript("window.__mhNative&&__mhNative('$type',$data)", null) }
    }

    private fun uriFor(url: String): Uri =
        app.offline.localAudio(url)?.let { Uri.fromFile(it) } ?: Uri.parse(url)              // downloaded: from the phone

    private fun meta(title: String, artist: String, art: String) = MediaMetadata.Builder().setTitle(title).setArtist(artist)
        .setArtworkUri(if (art.isEmpty()) null else Uri.parse(art)).build()

    // --- what the page calls (through PageBridge, on the main thread) ----------------------------------------------

    fun load(url: String, atMs: Long, title: String, artist: String, art: String) {
        setMix("")
        metadata = meta(title, artist, art)
        nextUrl = null
        announced = false; endedSent = false; failedAt = null
        val track = MediaItem.Builder().setMediaId("track").setUri(uriFor(url)).setMediaMetadata(metadata).build()
        val silence = MediaItem.Builder().setMediaId(SILENCE).setUri("asset:///silence.ogg").setMediaMetadata(metadata).build()
        exo.setMediaItems(listOf(track, silence), 0, atMs)
        exo.prepare()
    }

    /** What comes after the song playing ("" for nothing): queued behind it, and fetched into the cache. */
    fun setNext(url: String, title: String, artist: String, art: String) {
        if (!hasTrack) return
        val m = meta(title, artist, art)
        val i = (exo.currentMediaItemIndex + 1 until exo.mediaItemCount).firstOrNull { exo.getMediaItemAt(it).mediaId == NEXT }
        if (url.isEmpty()) { if (i != null) exo.removeMediaItem(i); nextUrl = null; return }
        if (onSilence()) return                                 // too late: the page is already moving on
        if (nextUrl == url && i != null) { nextMeta = m; exo.replaceMediaItem(i, exo.getMediaItemAt(i).buildUpon().setMediaMetadata(m).build()); return }
        nextUrl = url; nextMeta = m
        val item = MediaItem.Builder().setMediaId(NEXT).setUri(uriFor(url)).setMediaMetadata(m).build()
        if (i != null) exo.replaceMediaItem(i, item) else exo.addMediaItem(exo.currentMediaItemIndex + 1, item)
        preload(url)
    }

    fun play() {
        app.connectService()
        if (onSilence()) { endedSent = false; exo.seekTo(0, failedAt ?: 0); failedAt = null }   // played again after it ended (or failed)
        exo.play()
        if (mixing) spare.play()
    }

    fun pause() { exo.pause(); if (mixing) spare.pause() }

    /** Everything stops (the app swiped away). */
    fun stopAll() { cancelMix(); exo.pause(); exo.clearMediaItems() }

    fun seek(ms: Long) {
        if (onSilence()) return
        if (mixing) stopB()                    // (started again on the beat if it's still inside the overlap)
        endedSent = false
        exo.seekTo(0, ms)
    }

    fun setVolume(v: Float) {
        val vol = v.coerceIn(0f, 1f)
        if (mixing) baseVolume = vol else exo.volume = vol
    }

    // --- mixing into the next song (§20.15) ------------------------------------------------------------------------

    private class Mix(val url: String, val meta: MediaMetadata, val volume: Float, val outMs: Long, val endMs: Long,
                      val inMs: Long, val speed: Float)
    private var mix: Mix? = null
    private var mixing = false                 // both playing: the overlap
    private var baseVolume = 1f                // the song playing's own level while it fades out
    private var looping = false
    private var ticks = 0
    // Lining the next song up: a few early jumps while it's still quiet, each learning how long a jump takes to be
    // heard. (Not by nudging its speed: changing the speed often crashed Media3's time-stretcher, Sonic.)
    private var lag = START_MS
    private var jumps = 0
    private var settleAt = 0L
    // What each mix did, sent to the page at its end (and on to the Pi's log): how far apart the two were, sampled
    // every 100 ms, and each jump. For finding out why a mix sounds off (2026-12-18).
    private var report: JSONObject? = null
    private var samples = org.json.JSONArray()
    private var jumpLog = org.json.JSONArray()

    /** The mix into the next song, or "" for none (the next song then simply follows: setNext). */
    fun setMix(json: String) {
        if (json.isEmpty()) {
            if (mixing) return                 // (a mix under way carries on as it was)
            mix = null
            spare.stop(); spare.clearMediaItems()
            return
        }
        val o = JSONObject(json)
        val m = Mix(o.getString("url"), meta(o.optString("title"), o.optString("artist"), o.optString("art")),
            o.optDouble("volume", 1.0).toFloat().coerceIn(0f, 1f), o.getLong("outMs"), o.getLong("endMs"),
            o.getLong("inMs").coerceAtLeast(0), o.optDouble("speed", 1.0).toFloat().coerceIn(0.5f, 2f))
        if (mixing) { if (m.url == mix?.url) mix = m; return }
        val same = m.url == mix?.url && spare.mediaItemCount > 0
        mix = m
        if (!same) {
            val b = MediaItem.Builder().setMediaId("track").setUri(uriFor(m.url)).setMediaMetadata(m.meta).build()
            val silence = MediaItem.Builder().setMediaId(SILENCE).setUri("asset:///silence.ogg").setMediaMetadata(m.meta).build()
            spare.volume = 0f
            spare.playWhenReady = false
            spare.setMediaItems(listOf(b, silence), 0, m.inMs)
            spare.prepare()
            preload(m.url)
        }
        if (!looping) { looping = true; main.post { mixTick() } }
    }

    private fun sendReport(how: String) {
        val r = report ?: return
        report = null
        js("mixreport", r.put("how", how).put("samples", samples).put("jumps", jumpLog).put("lagEnd", lag))
    }

    private fun cancelMix() {
        if (mixing) { sendReport("cancelled"); stopB() }
        mix = null
        spare.stop(); spare.clearMediaItems()
    }

    private fun stopB() {
        spare.pause()
        spare.volume = 0f
        mixing = false
        exo.volume = baseVolume
    }

    /** Every 20 ms while a mix is planned: starts the next song on the beat, fades the two, keeps them together. */
    private fun mixTick() {
        val m = mix
        if (m == null) { looping = false; return }
        main.postDelayed({ mixTick() }, 20)
        if (onSilence()) return
        val a = exo.currentPosition
        val target = m.inMs + ((a - m.outMs) * m.speed).toLong()
        if (!mixing) {
            if (!exo.isPlaying || a < m.outMs - LEAD_MS || a >= m.endMs - 50 || target < 0) return
            mixing = true
            baseVolume = exo.volume
            jumps = 0
            spare.setPlaybackParameters(PlaybackParameters(m.speed))   // (once: steady through the overlap)
            spare.volume = 0f
            spare.seekTo(0, target + (lag * m.speed).toLong())
            spare.play()
            settleAt = android.os.SystemClock.uptimeMillis() + SETTLE_MS
            samples = org.json.JSONArray(); jumpLog = org.json.JSONArray(); ticks = 0
            report = JSONObject().put("url", m.url.takeLast(60)).put("outMs", m.outMs).put("endMs", m.endMs)
                .put("inMs", m.inMs).put("speed", m.speed.toDouble()).put("startA", a).put("startTarget", target)
                .put("lag0", lag).put("aSpeed", exo.playbackParameters.speed.toDouble())
                .put("aUrl", exo.currentMediaItem?.localConfiguration?.uri?.toString()?.takeLast(60) ?: "")
            return
        }
        if (a >= m.endMs) { finishMix(); return }
        val f = ((a - m.outMs).toDouble() / (m.endMs - m.outMs).coerceAtLeast(1)).coerceIn(0.0, 1.0)
        val fa = if (a < m.outMs || f < 0.5) 1.0 else cos((f - 0.5) / 0.5 * PI / 2)
        val fb = if (a < m.outMs) 0.0 else if (f < 0.5) sin(f / 0.5 * PI / 2) else 1.0
        exo.volume = (baseVolume * fa).toFloat()
        spare.volume = (m.volume * fb).toFloat()
        val now = android.os.SystemClock.uptimeMillis()
        if (spare.isPlaying && now >= settleAt) {     // kept on this song's beat
            val err = spare.currentPosition - target
            if (++ticks % 50 == 0) Log.d("MHMix", "f=${"%.2f".format(f)} err=${err}ms jumps=$jumps lag=${lag}ms")
            if (ticks % 5 == 0 && samples.length() < 600) {
                samples.put(org.json.JSONArray().put(a - m.outMs).put(err).put(spare.isPlaying)
                    .put(spare.playbackParameters.speed.toDouble()))
            }
            if (abs(err) > 15 && jumps < 4 && (f < 0.25 || abs(err) > 80)) {
                jumpLog.put(org.json.JSONArray().put(a - m.outMs).put(err).put(lag))
                lag = (lag - err / m.speed).toLong().coerceIn(0, 400)
                jumps++
                spare.seekTo(0, target + (lag * m.speed).toLong())
                settleAt = now + SETTLE_MS
            }
        }
    }

    /** The overlap is over: the song that was playing stops, the next one (already playing) is the player now. */
    private fun finishMix() {
        val m = mix ?: return
        sendReport("finished")
        val old = exo
        val b = spare
        mix = null
        mixing = false
        exo = b                                 // (first, so the old one's pause isn't reported to the page)
        spare = old
        old.volume = 0f
        old.setAudioAttributes(attributes, false)
        old.pause()
        old.clearMediaItems()
        b.setAudioAttributes(attributes, true)
        b.setPlaybackParameters(PlaybackParameters.DEFAULT)
        b.volume = m.volume
        if (!b.isPlaying) b.play()
        eq.settings = EqProcessor.Settings()    // (the page sets this song's)
        metadata = m.meta
        nextUrl = null
        announced = false; endedSent = false
        sessionPlayer = forwarding(b)
        onSwap(sessionPlayer)
        js("mixed", JSONObject().put("url", m.url).put("t", b.currentPosition / 1000.0)
            .apply { if (b.duration != C.TIME_UNSET) put("d", b.duration / 1000.0) })
        announce()
    }

    fun setEq(json: String) {
        val o = JSONObject(json)
        eq.settings = EqProcessor.Settings(o.optDouble("low", 0.0), o.optDouble("mid", 0.0), o.optDouble("high", 0.0),
            o.optDouble("pre", 0.0).coerceAtMost(0.0), o.optDouble("low_hz", 100.0), o.optDouble("mid_hz", 1000.0),
            o.optDouble("mid_q", 0.7), o.optDouble("high_hz", 8000.0))
    }

    /** Phones lose the network for a moment all the time: keep trying for about a minute; a missing file is final. */
    private class NetworkRetries : DefaultLoadErrorHandlingPolicy() {
        override fun getMinimumLoadableRetryCount(dataType: Int) = 20
        override fun getRetryDelayMsFor(info: LoadErrorHandlingPolicy.LoadErrorInfo): Long {
            val e = info.exception
            if (e is HttpDataSource.InvalidResponseCodeException && e.responseCode in 400..499) return C.TIME_UNSET
            return 3000
        }
    }

    companion object {
        private const val SILENCE = "silence"
        private const val NEXT = "next"
        private const val LEAD_MS = 600L       // the next song starts this early, silent, to be on the beat when heard
        private const val START_MS = 80L       // … and a player takes about this long to start (learnt as it goes)
        private const val SETTLE_MS = 400L     // after a start or a jump, how long before its place is measured
    }
}

/** What the page's script calls (window.MHApp). */
@UnstableApi
class PageBridge(private val app: App) {
    private val audio = app.audio
    private val main = Handler(Looper.getMainLooper())
    private fun on(f: () -> Unit) { main.post(f) }
    @JavascriptInterface fun load(url: String, atMs: Long, title: String, artist: String, art: String) =
        on { audio.load(url, atMs, title, artist, art) }
    @JavascriptInterface fun setNext(url: String, title: String, artist: String, art: String) =
        on { audio.setNext(url, title, artist, art) }
    @JavascriptInterface fun play() = on { audio.play() }
    @JavascriptInterface fun pause() = on { audio.pause() }
    @JavascriptInterface fun seek(ms: Long) = on { audio.seek(ms) }
    @JavascriptInterface fun setVolume(v: Float) = on { audio.setVolume(v) }
    @JavascriptInterface fun setEq(json: String) = on { audio.setEq(json) }
    // My own sets (§20.15, app 0.5.6): how the song playing mixes into the next ("" for none).
    @JavascriptInterface fun setMix(json: String) = on { audio.setMix(json) }
    // Find music's − / + in the notification: -1 = not Find music, 0 = neither chosen, 1 = −, 3 = +.
    @JavascriptInterface fun setVotes(v: Int) = on { audio.setVotes(if (v < 0) null else v) }
    // A DJ set playing: back / forward this many seconds in the notification (0: none; app 0.5.4, thread #91).
    @JavascriptInterface fun setSkip(seconds: Int) = on { audio.setSkip(seconds) }
    // Download on a playlist's menu.
    @JavascriptInterface fun offlineState(pid: Int): String = app.offline.state(pid).toString()
    @JavascriptInterface fun offlineSet(pid: Int, on: Boolean) = app.offline.set(pid, on)
    // The offline page's "Choose certificate".
    @JavascriptInterface fun chooseCertificate() = on { app.chooseCertificate() }
}

package au.lachlan.musichunter

import android.content.Context
import android.os.Handler
import androidx.media3.common.C
import androidx.media3.common.audio.AudioProcessor
import androidx.media3.common.audio.BaseAudioProcessor
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.Renderer
import androidx.media3.exoplayer.audio.AudioRendererEventListener
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.audio.DefaultAudioSink
import androidx.media3.exoplayer.audio.ForwardingAudioSink
import androidx.media3.exoplayer.audio.MediaCodecAudioRenderer
import androidx.media3.exoplayer.mediacodec.MediaCodecSelector
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.exp
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

/** How the next song comes in during a mix (thread #225), by places in that song (µs): at `inLevel` from `inUs`, at
 *  full from `midUs`, its bass held back until `endUs`. */
class Incoming(val inUs: Long, val midUs: Long, val endUs: Long, val inLevel: Double, val bassHz: Double, val bassDb: Double)

/** How the song playing goes out: a high-pass filter sweeping up from `fromHz` to `toHz` (evenly in pitch, resonance `q`)
 *  between `fromUs` and `endUs`, where it's cut (µs, places in that song). */
class Outgoing(val fromUs: Long, val endUs: Long, val fromHz: Double, val toHz: Double, val q: Double)

/**
 * A player's part in a mix (§20.15, thread #225), done on the samples themselves. A volume or an EQ set from outside is
 * heard up to 0.75 s late (the audio already on its way to the speaker), so the steps of a transition wouldn't land on
 * the beat; here each sample's place in its song is known, so they do.
 *
 * - The song coming in (`incoming`): its two levels, and its bass held back until the overlap's end.
 * - The song going out (`outgoing`): a high-pass filter sweeping up over the overlap's last quarter, silent from its end.
 * - Silence put in front of a song (`arm`): the next song's player starts seconds early, on silence, so where it really
 *   is can be measured, and the silence made longer or shorter (`shift`) until the song falls on the beat. No jump, which
 *   would start the player afresh, a different 150–550 ms late each time.
 */
@UnstableApi
class MixProcessor : BaseAudioProcessor() {
    @Volatile var incoming: Incoming? = null
    @Volatile var outgoing: Outgoing? = null
    /** The renderer's time less this is the place in the song (µs). */
    @Volatile var streamOffsetUs = 0L

    // The silence in front of the song now loaded, and how much of it is on its way already.
    private var armedUs = 0L
    private var padUs = 0L
    private var emittedUs = 0L
    // Where the song is: the renderer's time of its first sample since the last seek, and the frames since.
    private var fresh = true
    private var startUs = 0L
    private var frames = 0L
    private var sinceStart = 0L

    private var channels = 2
    private var rate = 44100
    private var filterFor: Incoming? = null
    private val coef = DoubleArray(5)
    private var state = Array(0) { DoubleArray(4) }          // two shelves × channel: x1, x2, y1, y2
    // The outgoing song's sweep: two high-passes (24 dB/octave), worked out again every SWEEP_STEP frames.
    private val sweep = Array(2) { DoubleArray(5) }
    private var sweepState = Array(0) { DoubleArray(4) }
    private var sweepIn = 0
    private var wet = 0.0                                    // how far the sweep has been brought in
    private var peak = 0.0                                   // (the resonance goes over full scale: held just under it)
    private var pair = DoubleArray(0)                        // one frame, a value per channel
    private var silence = ByteArray(0)

    // --- where the player is (its audio thread writes, the bridge reads) ----------------------------------------------
    private var lastRawUs = 0L
    private var clockUs = Long.MIN_VALUE                    // the sink's own position, the silence counted in
    private var clockAt = 0L

    /** Before the player is given a song (or a new place in it): this much silence goes in front. */
    @Synchronized fun arm(silenceUs: Long) { armedUs = silenceUs }

    /** The silence made longer (or shorter: what's on its way already can't be taken back). What it came to. */
    @Synchronized fun shift(us: Long): Long {
        val want = (padUs + us).coerceAtLeast(emittedUs)
        val done = want - padUs
        padUs = want
        return done
    }

    /** The same once the song itself is playing: a moment of silence put in, or a moment of the song left out. */
    @Synchronized fun slip(us: Long) {
        padUs += us
        if (us < 0) { emittedUs += us; dropUs = -us }
    }
    private var dropUs = 0L

    @get:Synchronized val silenceUs get() = padUs

    /** The place in the song being heard now (µs; the silence in front counts as places before its start), or null. */
    @Synchronized fun heardUs(speed: Float): Long? {
        if (clockUs == Long.MIN_VALUE) return null
        val since = (System.nanoTime() - clockAt) / 1000
        if (since > 200_000) return null
        return clockUs - padUs - streamOffsetUs + (since * speed).toLong()
    }

    /** From the sink: its position, in and out. */
    @Synchronized fun position(rawUs: Long): Long {
        // Going back by the silence's length: the sink counts afresh from here (a new speed, or the next song), so the
        // silence isn't in its count any more.
        if (padUs > 0 && clockUs != Long.MIN_VALUE && rawUs < lastRawUs - padUs / 2) padUs = 0
        lastRawUs = rawUs
        clockUs = rawUs
        clockAt = System.nanoTime()
        return rawUs - padUs
    }

    /** From the sink: everything on its way was thrown away (a seek, a new song). */
    @Synchronized fun flushed() {
        fresh = true
        padUs = 0; emittedUs = 0; dropUs = 0
        clockUs = Long.MIN_VALUE
    }

    /** From the sink: the renderer's time of a new buffer. */
    @Synchronized fun buffer(timeUs: Long) {
        if (fresh) {
            fresh = false
            padUs = armedUs; armedUs = 0; emittedUs = 0
            startUs = timeUs; frames = 0; sinceStart = 0
            restSweep()
            state.forEach { it.fill(0.0) }
        } else if (abs(timeUs - (startUs + frames * 1_000_000 / rate)) > 200_000) {    // (as the sink does)
            startUs = timeUs; frames = 0
        }
    }

    /** No mix any more. */
    fun clear() { incoming = null; outgoing = null }

    // --- the samples ---------------------------------------------------------------------------------------------------

    override fun onConfigure(input: AudioProcessor.AudioFormat): AudioProcessor.AudioFormat =
        if (input.encoding != C.ENCODING_PCM_16BIT) AudioProcessor.AudioFormat.NOT_SET else input

    override fun onFlush() {
        if (inputAudioFormat == AudioProcessor.AudioFormat.NOT_SET) return
        if (rate != inputAudioFormat.sampleRate && !fresh) {
            startUs += frames * 1_000_000 / rate
            frames = 0
        }
        rate = inputAudioFormat.sampleRate
        if (channels != inputAudioFormat.channelCount || state.isEmpty()) {
            channels = inputAudioFormat.channelCount
            state = Array(2 * channels) { DoubleArray(4) }
            sweepState = Array(2 * channels) { DoubleArray(4) }
            pair = DoubleArray(channels)
        }
        filterFor = null
        sweepIn = 0
    }

    @Synchronized override fun queueInput(inputBuffer: ByteBuffer) {
        val frameBytes = 2 * channels
        val left = (padUs - emittedUs) * rate / 1_000_000
        if (left > 0 && !fresh) {                            // (the song waits: its samples stay in the buffer)
            val n = left.coerceAtMost(1024).toInt()
            val bytes = n * frameBytes
            if (silence.size < bytes) silence = ByteArray(bytes)
            val out = replaceOutputBuffer(bytes)
            out.put(silence, 0, bytes)
            out.flip()
            emittedUs = if (n.toLong() == left) padUs else emittedUs + n * 1_000_000L / rate
            return
        }
        if (dropUs > 0 && inputBuffer.hasRemaining()) {
            val drop = (dropUs * rate / 1_000_000).coerceAtMost((inputBuffer.remaining() / frameBytes).toLong()).toInt()
            inputBuffer.position(inputBuffer.position() + drop * frameBytes)
            frames += drop
            dropUs = if (inputBuffer.hasRemaining()) 0 else dropUs - drop * 1_000_000L / rate
        }
        val size = inputBuffer.remaining()
        if (size == 0) return
        val out = replaceOutputBuffer(size)
        val n = size / frameBytes
        val from = startUs + frames * 1_000_000 / rate - streamOffsetUs
        val to = from + n * 1_000_000L / rate
        val b = incoming
        val o = outgoing
        frames += n
        if ((b == null || from >= b.endUs) && (o == null || to < minOf(o.fromUs, o.endUs - CUT_US))) {   // as it is
            sinceStart += n
            restSweep()
            out.put(inputBuffer)
            out.flip()
            return
        }
        if (b != null && filterFor !== b) {
            shelf(coef, b.bassHz, b.bassDb / 2)
            state.forEach { it.fill(0.0) }
            filterFor = b
        }
        val quick = 50.0 / rate                              // (the sweep comes in over 20 ms, part way up too: no click)
        val release = exp(-1.0 / (PEAK_S * rate))
        val inp = inputBuffer.order(ByteOrder.nativeOrder())
        out.order(ByteOrder.nativeOrder())
        for (i in 0 until n) {
            val at = from + i * 1_000_000L / rate
            var gain = 1.0
            var bass = 1.0                                   // how much of its bass is let through
            if (b != null) {
                gain = when {
                    at < b.midUs - STEP_US -> b.inLevel * ramp(at, b.inUs, START_US)
                    else -> b.inLevel + (1 - b.inLevel) * ramp(at, b.midUs, STEP_US)
                }
                bass = ramp(at, b.endUs, START_US)
                if (sinceStart < rate / 100) gain *= sinceStart * 100.0 / rate      // (started inside the overlap)
            }
            if (o != null) {
                gain *= 1 - ramp(at, o.endUs, CUT_US)
            }
            val sweeping = o != null && at >= o.fromUs
            if (sweeping) {
                if (sweepIn == 0) {
                    val f = o!!.fromHz * (o.toHz / o.fromHz).pow(ramp(at, o.endUs, o.endUs - o.fromUs))
                    highPass(sweep[0], f, 0.5412)
                    highPass(sweep[1], f, o.q)
                }
                sweepIn = (sweepIn + 1) % SWEEP_STEP
                wet = minOf(1.0, wet + quick)
                peak *= release
            }
            sinceStart++
            for (ch in 0 until channels) {
                val v = inp.short.toDouble()
                var y = v
                if (bass < 1) {
                    for (s in 0 until 2) y = filter(coef, state[s * channels + ch], y)
                    y += bass * (v - y)
                }
                if (sweeping) {
                    val dry = y
                    for (s in 0 until 2) y = filter(sweep[s], sweepState[s * channels + ch], y)
                    y = dry + wet * (y - dry)
                    peak = maxOf(peak, abs(y))
                }
                pair[ch] = y
            }
            if (sweeping && peak > FULL) gain *= FULL / peak
            for (y in pair) out.putShort((y * gain).roundToInt().coerceIn(-32768, 32767).toShort())
        }
        out.flip()
    }

    /** 0 until `len` before `end`, 1 from `end`. */
    private fun ramp(at: Long, end: Long, len: Long): Double =
        ((at - (end - len)).toDouble() / len).coerceIn(0.0, 1.0)

    private fun restSweep() {
        if (wet == 0.0) return
        wet = 0.0; peak = 0.0; sweepIn = 0
        sweepState.forEach { it.fill(0.0) }
    }

    private fun filter(c: DoubleArray, z: DoubleArray, v: Double): Double {
        val y = c[0] * v + c[1] * z[0] + c[2] * z[1] - c[3] * z[2] - c[4] * z[3]
        z[1] = z[0]; z[0] = v; z[3] = z[2]; z[2] = y
        return y
    }

    /** The same low shelf as the browser's and EqProcessor's. */
    private fun shelf(c: DoubleArray, f: Double, db: Double) {
        val a = 10.0.pow(db / 40)
        val w = 2 * PI * f.coerceAtMost(rate * 0.45) / rate
        val cs = cos(w)
        val sq = 2 * sqrt(a) * sin(w) / (2 * 0.7071)
        val a0 = (a + 1) + (a - 1) * cs + sq
        c[0] = a * ((a + 1) - (a - 1) * cs + sq) / a0
        c[1] = 2 * a * ((a - 1) - (a + 1) * cs) / a0
        c[2] = a * ((a + 1) - (a - 1) * cs - sq) / a0
        c[3] = -2 * ((a - 1) + (a + 1) * cs) / a0
        c[4] = ((a + 1) + (a - 1) * cs - sq) / a0
    }

    private fun highPass(c: DoubleArray, f: Double, q: Double) {
        val w = 2 * PI * f.coerceAtMost(rate * 0.45) / rate
        val cs = cos(w)
        val al = sin(w) / (2 * q)
        c[0] = (1 + cs) / 2 / (1 + al)
        c[1] = -2 * c[0]
        c[2] = c[0]
        c[3] = -2 * cs / (1 + al)
        c[4] = (1 - al) / (1 + al)
    }

    companion object {
        private const val SWEEP_STEP = 32
        private const val PEAK_S = 0.08              // how soon a held-down peak lets go
        private const val FULL = 32767.0
        private const val START_US = 8_000L          // coming in, and its bass: just ahead of the beat, so the kick is whole
        private const val STEP_US = 30_000L          // up to full
        private const val CUT_US = 15_000L           // the old song's end
    }
}

/** Tells the MixProcessor where the audio passing through belongs, and takes its silence out of the player's position. */
@UnstableApi
private class MixSink(sink: AudioSink, private val mix: MixProcessor) : ForwardingAudioSink(sink) {
    private var taken = true
    override fun handleBuffer(buffer: ByteBuffer, presentationTimeUs: Long, encodedAccessUnitCount: Int): Boolean {
        if (taken && buffer.hasRemaining()) mix.buffer(presentationTimeUs)
        taken = super.handleBuffer(buffer, presentationTimeUs, encodedAccessUnitCount)
        return taken
    }
    override fun getCurrentPositionUs(sourceEnded: Boolean): Long {
        val raw = super.getCurrentPositionUs(sourceEnded)
        return if (raw == AudioSink.CURRENT_POSITION_NOT_SET) raw else mix.position(raw)
    }
    override fun flush() { mix.flushed(); taken = true; super.flush() }
    override fun reset() { mix.flushed(); taken = true; super.reset() }
}

/** A player's audio path: the mix, then the live EQ. */
@UnstableApi
class MixRenderers(context: Context, private val mix: MixProcessor, private val eq: EqProcessor) : DefaultRenderersFactory(context) {
    override fun buildAudioSink(context: Context, enableFloatOutput: Boolean, enableAudioTrackPlaybackParams: Boolean): AudioSink =
        MixSink(DefaultAudioSink.Builder(context).setAudioProcessors(arrayOf(mix, eq))
            .setEnableAudioTrackPlaybackParams(enableAudioTrackPlaybackParams).build(), mix)

    override fun buildAudioRenderers(context: Context, extensionRendererMode: Int, mediaCodecSelector: MediaCodecSelector,
                                     enableDecoderFallback: Boolean, audioSink: AudioSink, eventHandler: Handler,
                                     eventListener: AudioRendererEventListener, out: ArrayList<Renderer>) {
        out.add(object : MediaCodecAudioRenderer(context, codecAdapterFactory, mediaCodecSelector, enableDecoderFallback,
            eventHandler, eventListener, audioSink) {
            override fun onOutputStreamOffsetUsChanged(outputStreamOffsetUs: Long) {
                super.onOutputStreamOffsetUsChanged(outputStreamOffsetUs)
                mix.streamOffsetUs = outputStreamOffsetUs
            }
        })
    }
}

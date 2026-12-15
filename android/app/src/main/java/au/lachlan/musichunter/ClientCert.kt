package au.lachlan.musichunter

import android.app.Activity
import android.content.Context
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.security.KeyChain
import android.util.Log
import android.webkit.ClientCertRequest
import java.net.Socket
import java.security.Principal
import java.security.PrivateKey
import java.security.cert.X509Certificate
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.SSLSocket
import javax.net.ssl.X509ExtendedKeyManager
import kotlin.concurrent.thread

/**
 * The client certificate for the public address (thread #76): Cloudflare only lets a request through to
 * https://music.lachlanrush.com if it carries the certificate installed on the phone as a user credential.
 *
 * Only the certificate's alias is saved (SharedPreferences); the key and chain stay in Android's KeyChain and are only
 * held in memory while the app runs, and never copied, logged or written anywhere. The key is offered only to the
 * server's own host, and only when that server asks for a certificate, so other https requests (Google Fonts) are
 * unaffected.
 *
 * Two ways a request reaches the server, both covered:
 * - the app's own requests (pages and data through [Offline], updates, the player's streams): the default
 *   HttpsURLConnection socket factory, whose key manager answers with the saved alias;
 * - the page's own requests (POSTs, Find music…): [answer] for WebView's onReceivedClientCertRequest.
 */
class ClientCert(private val context: Context, private val server: () -> String) {
    private val prefs = context.getSharedPreferences("client_cert", Context.MODE_PRIVATE)
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var loaded: Pair<PrivateKey, Array<X509Certificate>>? = null
    @Volatile private var asking = false

    /** Called when the alias changes (chosen, or cleared because it stopped working). */
    var onChanged: (chosen: Boolean) -> Unit = {}

    val alias: String? get() = prefs.getString(KEY, null)
    val needed: Boolean get() = serverHost() != null && alias == null

    private fun serverHost(): String? = Uri.parse(server()).takeIf { it.scheme == "https" }?.host

    /** At app start, and again whenever the alias changes: a fresh context means no connection or TLS session made
     *  without the certificate (or with an old one) is reused. */
    fun install() {
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(arrayOf(KeyManager()), null, null)            // trust: the system's, as before
        HttpsURLConnection.setDefaultSSLSocketFactory(ctx.socketFactory)
    }

    /** The key and chain for the saved alias, or null. Never on the main thread (KeyChain blocks). If the alias no
     *  longer works (the certificate was removed), it's forgotten so the app asks again. */
    fun keyAndChain(): Pair<PrivateKey, Array<X509Certificate>>? {
        loaded?.let { return it }
        val a = alias ?: return null
        val pair = try {
            val key = KeyChain.getPrivateKey(context, a)
            val chain = KeyChain.getCertificateChain(context, a)
            if (key != null && !chain.isNullOrEmpty()) key to chain else null
        } catch (e: Exception) {
            Log.w(TAG, "Certificate unavailable: ${e.javaClass.simpleName}")
            null
        }
        if (pair == null) { forget(); return null }
        loaded = pair
        return pair
    }

    private fun forget() {
        if (alias == null) return
        Log.i(TAG, "Saved certificate no longer works; will ask again")
        prefs.edit().remove(KEY).apply()
        loaded = null
        install()
        main.post { onChanged(false) }
    }

    /** Ask for the certificate (once at a time); [done] hears whether one was chosen. */
    fun choose(activity: Activity, done: (Boolean) -> Unit = {}) {
        val host = serverHost() ?: return done(false)
        if (asking) return done(false)
        asking = true
        KeyChain.choosePrivateKeyAlias(activity, { chosen ->
            // (on a binder thread) Check it works before saving it.
            val ok = chosen != null && try {
                KeyChain.getPrivateKey(context, chosen) != null
            } catch (e: Exception) { false }
            if (ok) {
                prefs.edit().putString(KEY, chosen).apply()
                loaded = null
                install()
            }
            main.post {
                asking = false
                if (ok) onChanged(true)
                done(ok)
            }
        }, arrayOf("RSA", "EC"), null, Uri.parse(server()), alias ?: HINT)
        Log.i(TAG, "Asking for the client certificate for $host")
    }

    /** WebView's own request for a certificate (its POSTs and other requests the app doesn't fetch for it). */
    fun answer(request: ClientCertRequest, activity: () -> Activity?) {
        if (request.host != serverHost()) { request.cancel(); return }
        thread(isDaemon = true, name = "client-cert") {
            val pair = keyAndChain()
            if (pair != null) { request.proceed(pair.first, pair.second); return@thread }
            // None (or it stopped working): ask, if there's a window to ask in; WebView waits for the answer.
            main.post {
                val a = activity()
                if (a == null) { request.cancel(); return@post }
                choose(a) { ok ->
                    if (!ok) { request.cancel(); return@choose }
                    thread(isDaemon = true) {
                        keyAndChain()?.let { request.proceed(it.first, it.second) } ?: request.cancel()
                    }
                }
            }
        }
    }

    /** Answers the server's request for a certificate during the TLS handshake: the saved alias, for our host only. */
    private inner class KeyManager : X509ExtendedKeyManager() {
        private fun aliasFor(host: String?): String? {
            val a = alias ?: return null
            val ours = serverHost() ?: return null
            if (host != null && !host.equals(ours, ignoreCase = true)) return null
            return a.takeIf { keyAndChain() != null }
        }

        override fun chooseClientAlias(keyType: Array<out String>?, issuers: Array<out Principal>?, socket: Socket?): String? {
            val host = (socket as? SSLSocket)?.handshakeSession?.peerHost
            return aliasFor(host)
        }

        override fun chooseEngineClientAlias(keyType: Array<out String>?, issuers: Array<out Principal>?, engine: SSLEngine?) =
            aliasFor(engine?.peerHost)

        override fun getCertificateChain(alias: String?): Array<X509Certificate>? =
            if (alias != null && alias == this@ClientCert.alias) keyAndChain()?.second else null

        override fun getPrivateKey(alias: String?): PrivateKey? =
            if (alias != null && alias == this@ClientCert.alias) keyAndChain()?.first else null

        override fun getClientAliases(keyType: String?, issuers: Array<out Principal>?) = alias?.let { arrayOf(it) }
        override fun getServerAliases(keyType: String?, issuers: Array<out Principal>?): Array<String>? = null
        override fun chooseServerAlias(keyType: String?, issuers: Array<out Principal>?, socket: Socket?): String? = null
    }

    companion object {
        private const val TAG = "MusicHunter"
        private const val KEY = "alias"
        private const val HINT = "lachlanrush phone"
    }
}

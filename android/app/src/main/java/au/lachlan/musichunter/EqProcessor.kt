package au.lachlan.musichunter

import androidx.media3.common.C
import androidx.media3.common.audio.AudioProcessor
import androidx.media3.common.audio.BaseAudioProcessor
import androidx.media3.common.util.UnstableApi
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * A song's EQ, live (2026-12-10): a low shelf, a wide bell and a high shelf, the same RBJ biquads as ffmpeg's and the
 * browser's, so what's heard while setting it is what the Pi renders. The page sends only the difference between the
 * song's EQ and the one rendered into the file playing, so it's usually flat (passed straight through). `pre` (dB, ≤ 0)
 * takes a boost down first so 16-bit samples can't clip; the page gives it back in the volume.
 */
@UnstableApi
class EqProcessor : BaseAudioProcessor() {
    data class Settings(val low: Double = 0.0, val mid: Double = 0.0, val high: Double = 0.0, val pre: Double = 0.0,
                        val lowHz: Double = 100.0, val midHz: Double = 1000.0, val midQ: Double = 0.7,
                        val highHz: Double = 8000.0) {
        val flat get() = low == 0.0 && mid == 0.0 && high == 0.0 && pre == 0.0
    }

    @Volatile var settings = Settings()

    private var applied: Settings? = null
    private var rate = 44100
    private var channels = 2
    private val coef = Array(3) { DoubleArray(5) }          // per band: b0, b1, b2, a1, a2 (over a0)
    private var state = Array(0) { DoubleArray(4) }          // per band × channel: x1, x2, y1, y2
    private var gain = 1.0

    override fun onConfigure(input: AudioProcessor.AudioFormat): AudioProcessor.AudioFormat {
        if (input.encoding != C.ENCODING_PCM_16BIT) return AudioProcessor.AudioFormat.NOT_SET   // (passed through)
        rate = input.sampleRate
        channels = input.channelCount
        applied = null
        return input
    }

    override fun queueInput(inputBuffer: ByteBuffer) {
        val size = inputBuffer.remaining()
        if (size == 0) return
        val out = replaceOutputBuffer(size)
        val s = settings
        if (s.flat) {
            if (applied?.flat == false) state.forEach { it.fill(0.0) }
            applied = s
            out.put(inputBuffer)
            out.flip()
            return
        }
        if (s != applied) prepare(s)
        val inp = inputBuffer.order(ByteOrder.nativeOrder())
        out.order(ByteOrder.nativeOrder())
        var ch = 0
        while (inp.remaining() >= 2) {
            var v = inp.short * gain
            for (b in 0 until 3) {
                val c = coef[b]
                val z = state[b * channels + ch]
                val y = c[0] * v + c[1] * z[0] + c[2] * z[1] - c[3] * z[2] - c[4] * z[3]
                z[1] = z[0]; z[0] = v; z[3] = z[2]; z[2] = y
                v = y
            }
            out.putShort(v.roundToInt().coerceIn(-32768, 32767).toShort())
            ch = (ch + 1) % channels
        }
        out.flip()
    }

    private fun prepare(s: Settings) {
        if (state.size != 3 * channels) state = Array(3 * channels) { DoubleArray(4) }
        gain = 10.0.pow(s.pre / 20)
        shelf(coef[0], s.lowHz, s.low, high = false)
        bell(coef[1], s.midHz, s.mid, s.midQ)
        shelf(coef[2], s.highHz, s.high, high = true)
        applied = s
    }

    private fun bell(c: DoubleArray, f: Double, db: Double, q: Double) {
        val a = 10.0.pow(db / 40)
        val w = 2 * PI * f.coerceAtMost(rate * 0.45) / rate
        val alpha = sin(w) / (2 * q)
        val a0 = 1 + alpha / a
        set(c, a0, 1 + alpha * a, -2 * cos(w), 1 - alpha * a, -2 * cos(w), 1 - alpha / a)
    }

    private fun shelf(c: DoubleArray, f: Double, db: Double, high: Boolean) {
        val a = 10.0.pow(db / 40)
        val w = 2 * PI * f.coerceAtMost(rate * 0.45) / rate
        val cs = cos(w)
        val sq = 2 * sqrt(a) * sin(w) / (2 * 0.7071)
        if (!high) set(c, (a + 1) + (a - 1) * cs + sq,
            a * ((a + 1) - (a - 1) * cs + sq), 2 * a * ((a - 1) - (a + 1) * cs), a * ((a + 1) - (a - 1) * cs - sq),
            -2 * ((a - 1) + (a + 1) * cs), (a + 1) + (a - 1) * cs - sq)
        else set(c, (a + 1) - (a - 1) * cs + sq,
            a * ((a + 1) + (a - 1) * cs + sq), -2 * a * ((a - 1) + (a + 1) * cs), a * ((a + 1) + (a - 1) * cs - sq),
            2 * ((a - 1) - (a + 1) * cs), (a + 1) - (a - 1) * cs - sq)
    }

    private fun set(c: DoubleArray, a0: Double, b0: Double, b1: Double, b2: Double, a1: Double, a2: Double) {
        c[0] = b0 / a0; c[1] = b1 / a0; c[2] = b2 / a0; c[3] = a1 / a0; c[4] = a2 / a0
    }

    override fun onFlush() { state.forEach { it.fill(0.0) } }

    override fun onReset() { settings = Settings(); applied = null; state = Array(0) { DoubleArray(4) } }
}

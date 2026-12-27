package com.screenconnect.client

import android.app.KeyguardManager
import android.content.BroadcastReceiver
import android.content.ComponentCallbacks
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.res.Configuration
import android.hardware.display.DisplayManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import android.view.Display
import android.view.Surface
import android.view.WindowManager

/**
 * Background-safe auto-rotation & lockscreen/screen-power monitor registered on Application context.
 *
 * Unlike Activity.onConfigurationChanged (which stops firing when the app is
 * backgrounded in Share Mode), DisplayManager.DisplayListener + BroadcastReceiver
 * fire whenever the device rotates, locks, unlocks, or turns the screen on/off!
 */
object OrientationMonitor {
    private const val TAG = "SC.Orientation"

    data class DisplayGeometry(val width: Int, val height: Int, val rotationDeg: Int)
    data class ScreenState(val locked: Boolean, val screenOn: Boolean)

    private var appContext: Context? = null
    private var displayManager: DisplayManager? = null
    private var lastReported: DisplayGeometry? = null
    private var lastScreenState: ScreenState? = null
    private var listener: ((DisplayGeometry) -> Unit)? = null
    private var screenStateListener: ((ScreenState) -> Unit)? = null
    private val mainHandler = Handler(Looper.getMainLooper())
    private var started = false

    private val displayListener = object : DisplayManager.DisplayListener {
        override fun onDisplayAdded(displayId: Int) {}
        override fun onDisplayRemoved(displayId: Int) {}
        override fun onDisplayChanged(displayId: Int) {
            if (displayId == Display.DEFAULT_DISPLAY) {
                dispatchIfChanged()
                dispatchScreenStateIfChanged()
            }
        }
    }

    private val screenReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            dispatchScreenStateIfChanged(force = true)
        }
    }

    private val configCallbacks = object : ComponentCallbacks {
        override fun onConfigurationChanged(newConfig: Configuration) {
            dispatchIfChanged()
        }
        override fun onLowMemory() {}
    }

    fun start(context: Context) {
        if (started) return
        started = true
        appContext = context.applicationContext
        displayManager = appContext?.getSystemService(Context.DISPLAY_SERVICE) as? DisplayManager
        displayManager?.registerDisplayListener(displayListener, mainHandler)
        appContext?.registerComponentCallbacks(configCallbacks)
        val filter = IntentFilter().apply {
            addAction(Intent.ACTION_SCREEN_OFF)
            addAction(Intent.ACTION_SCREEN_ON)
            addAction(Intent.ACTION_USER_PRESENT)
        }
        runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                appContext?.registerReceiver(screenReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
            } else {
                appContext?.registerReceiver(screenReceiver, filter)
            }
        }
        lastReported = readGeometry()
        lastScreenState = currentScreenState()
        Log.i(TAG, "started: initial=${lastReported} screen=${lastScreenState}")
    }

    fun setListener(cb: ((DisplayGeometry) -> Unit)?) {
        listener = cb
    }

    fun setScreenStateListener(cb: ((ScreenState) -> Unit)?) {
        screenStateListener = cb
    }

    fun currentScreenState(): ScreenState {
        val ctx = appContext ?: return ScreenState(locked = false, screenOn = true)
        val km = ctx.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
        val pm = ctx.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val locked = runCatching { km?.isKeyguardLocked == true }.getOrDefault(false)
        val screenOn = runCatching { pm?.isInteractive != false }.getOrDefault(true)
        return ScreenState(locked = locked, screenOn = screenOn)
    }

    fun dispatchScreenStateIfChanged(force: Boolean = false) {
        mainHandler.postDelayed({
            val st = currentScreenState()
            if (force || st != lastScreenState) {
                lastScreenState = st
                NativeLogBridge.info("SCREEN", "屏幕/锁屏状态变化", "locked=${st.locked} screenOn=${st.screenOn}")
                screenStateListener?.invoke(st)
            }
        }, 120L)
    }

    fun currentGeometry(): DisplayGeometry {
        return readGeometry() ?: DisplayGeometry(1920, 1080, 0)
    }

    fun dispatchIfChanged(force: Boolean = false) {
        // Delay slightly so WindowMetrics finishes updating after rotation transition
        mainHandler.postDelayed({
            val geo = readGeometry() ?: return@postDelayed
            if (force || geo != lastReported) {
                lastReported = geo
                Log.i(TAG, "display changed -> ${geo.width}x${geo.height} rot=${geo.rotationDeg}")
                listener?.invoke(geo)
            }
        }, 80L)
    }

    private fun readGeometry(): DisplayGeometry? {
        val ctx = appContext ?: return null
        val wm = ctx.getSystemService(Context.WINDOW_SERVICE) as? WindowManager ?: return null
        val dm = displayManager ?: (ctx.getSystemService(Context.DISPLAY_SERVICE) as? DisplayManager)
        val display = dm?.getDisplay(Display.DEFAULT_DISPLAY)

        val rotDeg = when (display?.rotation ?: Surface.ROTATION_0) {
            Surface.ROTATION_90 -> 90
            Surface.ROTATION_180 -> 180
            Surface.ROTATION_270 -> 270
            else -> 0
        }

        val (w, h) = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val bounds = wm.maximumWindowMetrics.bounds
            bounds.width() to bounds.height()
        } else {
            val metrics = ctx.resources.displayMetrics
            metrics.widthPixels to metrics.heightPixels
        }

        if (w <= 0 || h <= 0) return null
        return DisplayGeometry(w, h, rotDeg)
    }
}

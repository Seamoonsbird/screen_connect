package com.screenconnect.client

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.ImageView
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

/**
 * Share Mode Floating Windows Manager (`TYPE_APPLICATION_OVERLAY`).
 *
 * When Windows apps are dragged onto (or straddle the edge of) the Parsec VDD
 * virtual screen in Share Mode, the PC streams ONLY the protruding portion of
 * each window. This manager creates/moves/resizes/Z-orders/removes native
 * Android floating overlay windows at the exact matching screen positions and
 * forwards touches on those overlays back to the PC!
 *
 * ONLY used in Share Mode — PC Mirror and Extend modes never touch overlays.
 */
object ShareOverlayManager {
    private const val TAG = "SC.ShareOverlay"
    // Transparent outer touch halo (in dp) around each floating PC window so fingers
    // can effortlessly grab Windows' ~8px invisible resize border without leaving the overlay!
    private const val RESIZE_HALO_DP = 14f

    private data class FloatingWin(
        val id: Long,
        val wm: WindowManager,
        val container: FrameLayout,
        val imageView: ImageView,
        val params: WindowManager.LayoutParams,
        var z: Int,
        var padLeft: Int,
        var padTop: Int,
        var contentW: Int,
        var contentH: Int,
        var lastBitmap: Bitmap? = null,
    )

    private val mainHandler = Handler(Looper.getMainLooper())
    private val decodeExec = Executors.newSingleThreadExecutor { r ->
        Thread(r, "sc-share-win-decode").apply { isDaemon = true }
    }
    private val windows = ConcurrentHashMap<Long, FloatingWin>()
    private var padVisible = false

    fun setPadVisible(visible: Boolean) {
        padVisible = visible
        for (win in windows.values) {
            win.container.visibility = if (visible) View.GONE else View.VISIBLE
        }
    }
    private val pendingFrames = ConcurrentHashMap<Long, ByteArray>()
    @Volatile private var inputCallback: ((Map<String, Any>) -> Unit)? = null
    @Volatile private var lastPermWarnMs: Long = 0L

    fun setInputCallback(cb: ((Map<String, Any>) -> Unit)?) {
        inputCallback = cb
    }

    /** Reconcile floating Android overlay windows against PC's latest layout list. */
    fun updateWindows(context: Context, specs: List<Map<String, Any>>) {
        val a11ySvc = AccessibilityServiceHelper.service
        val canAppOverlay = Settings.canDrawOverlays(context)
        if (!canAppOverlay && a11ySvc == null) {
            if (specs.isNotEmpty()) {
                val now = System.currentTimeMillis()
                if (now - lastPermWarnMs > 3000L) {
                    lastPermWarnMs = now
                    Log.w(TAG, "cannot draw share-mode floating windows: neither overlay permission nor accessibility bound")
                    NativeLogBridge.warn("SHARE", "无法显示PC悬浮窗", "无障碍服务未绑定且未授悬浮窗权限")
                }
            }
            return
        }
        // Prefer TYPE_ACCESSIBILITY_OVERLAY (via AccessibilityService) — identical to
        // ScreenConnectInjector's cursor overlay — so Honor/Android 15-17 never blocks
        // or hides floating PC windows in the background, and bringCursorToFront() keeps
        // the pointer cleanly above them in the same window layer. Fall back to
        // TYPE_APPLICATION_OVERLAY if Accessibility is unbound.
        val preferA11y = a11ySvc != null
        val primaryCtx: Context = if (preferA11y) a11ySvc!! else context.applicationContext
        val primaryWm = primaryCtx.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val geo = OrientationMonitor.currentGeometry()
        val screenW = geo.width.coerceAtLeast(1)
        val screenH = geo.height.coerceAtLeast(1)
        val haloPx = (RESIZE_HALO_DP * primaryCtx.resources.displayMetrics.density).toInt().coerceIn(16, 56)

        mainHandler.post {
            val activeIds = HashSet<Long>()
            val sorted = specs.sortedBy { (it["z"] as? Number)?.toInt() ?: 0 }

            for (spec in sorted) {
                val id = (spec["id"] as? Number)?.toLong() ?: continue
                val nx = ((spec["x"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.0, 1.0)
                val ny = ((spec["y"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.0, 1.0)
                val nw = ((spec["w"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.01, 1.0)
                val nh = ((spec["h"] as? Number)?.toDouble() ?: 0.0).coerceIn(0.01, 1.0)
                val z = (spec["z"] as? Number)?.toInt() ?: 0
                val title = spec["title"]?.toString() ?: ""
                val isSysOverlay = spec["sys"] == true

                val px = (nx * screenW).toInt()
                val py = (ny * screenH).toInt()
                val pw = (nw * screenW).toInt().coerceAtLeast(32)
                val ph = (nh * screenH).toInt().coerceAtLeast(32)

                // System popups (IME candidate bar / Ink) don't need a resize halo;
                // regular Windows apps get a transparent 14dp touch halo clipped to screen bounds!
                val hPad = if (isSysOverlay) 0 else haloPx
                val padLeft = if (px > 0) hPad.coerceAtMost(px) else 0
                val padTop = if (py > 0) hPad.coerceAtMost(py) else 0
                val padRight = if (px + pw < screenW) hPad.coerceAtMost(screenW - (px + pw)) else 0
                val padBottom = if (py + ph < screenH) hPad.coerceAtMost(screenH - (py + ph)) else 0

                val winX = px - padLeft
                val winY = py - padTop
                val winW = pw + padLeft + padRight
                val winH = ph + padTop + padBottom

                activeIds.add(id)
                val existing = windows[id]
                if (existing == null) {
                    var created = createOverlay(
                        primaryCtx, primaryWm, preferA11y, id,
                        winX, winY, winW, winH,
                        padLeft, padTop, pw, ph, z,
                    )
                    if (created == null && preferA11y && canAppOverlay) {
                        val fbCtx = context.applicationContext
                        val fbWm = fbCtx.getSystemService(Context.WINDOW_SERVICE) as WindowManager
                        created = createOverlay(
                            fbCtx, fbWm, false, id,
                            winX, winY, winW, winH,
                            padLeft, padTop, pw, ph, z,
                        )
                    }
                    if (created != null) {
                        windows[id] = created
                        NativeLogBridge.info(
                            "SHARE",
                            "显示PC悬浮窗",
                            "id=$id title=$title rect=${px},${py} ${pw}x${ph} halo=$hPad a11y=$preferA11y",
                        )
                        // Apply any JPEG frame that arrived before addView completed!
                        pendingFrames.remove(id)?.let { buffered ->
                            decodeAndApply(id, buffered)
                        }
                        // Keep PC mouse pointer arrow drawn ON TOP of this floating PC window!
                        ScreenConnectInjector.get(context).bringCursorToFront()
                    }
                } else {
                    val p = existing.params
                    val geoChanged = p.x != winX || p.y != winY || p.width != winW || p.height != winH
                    val padChanged = existing.padLeft != padLeft || existing.padTop != padTop ||
                        existing.contentW != pw || existing.contentH != ph
                    if (padChanged) {
                        existing.padLeft = padLeft
                        existing.padTop = padTop
                        existing.contentW = pw
                        existing.contentH = ph
                        val lp = FrameLayout.LayoutParams(pw, ph).apply {
                            leftMargin = padLeft
                            topMargin = padTop
                        }
                        existing.imageView.layoutParams = lp
                    }
                    if (geoChanged) {
                        p.x = winX
                        p.y = winY
                        p.width = winW
                        p.height = winH
                        runCatching { existing.wm.updateViewLayout(existing.container, p) }
                    }
                    existing.z = z
                }
            }

            // Remove windows that left the virtual display or closed on PC
            val staleIds = windows.keys.filter { it !in activeIds }
            for (sid in staleIds) {
                pendingFrames.remove(sid)
                val removed = windows.remove(sid) ?: continue
                runCatching { removed.wm.removeView(removed.container) }
                removed.lastBitmap?.recycle()
            }
            if (staleIds.isNotEmpty() && activeIds.isEmpty()) {
                NativeLogBridge.info("SHARE", "关闭PC悬浮窗", "removed=${staleIds.size}")
            }
        }
    }

    /** Decode a JPEG frame for `windowId` off-main-thread and render it onto its overlay. */
    fun pushWindowFrame(windowId: Long, jpegBytes: ByteArray) {
        if (jpegBytes.isEmpty()) return
        if (!windows.containsKey(windowId)) {
            // Buffer latest frame so first static window frame isn't dropped while
            // updateWindows() is still creating the overlay on mainHandler!
            pendingFrames[windowId] = jpegBytes
            return
        }
        decodeAndApply(windowId, jpegBytes)
    }

    private fun decodeAndApply(windowId: Long, jpegBytes: ByteArray) {
        decodeExec.execute {
            val bmp = BitmapFactory.decodeByteArray(jpegBytes, 0, jpegBytes.size) ?: return@execute
            mainHandler.post {
                val win = windows[windowId]
                if (win == null) {
                    bmp.recycle()
                    return@post
                }
                val old = win.lastBitmap
                win.imageView.setImageBitmap(bmp)
                win.lastBitmap = bmp
                if (old != null && old != bmp && !old.isRecycled) {
                    old.recycle()
                }
            }
        }
    }

    /** Dismiss all floating PC window overlays (e.g. leaving Share Mode or disconnect). */
    fun clearAll(context: Context) {
        pendingFrames.clear()
        mainHandler.post {
            for ((_, win) in windows) {
                runCatching { win.wm.removeView(win.container) }
                win.lastBitmap?.recycle()
            }
            windows.clear()
        }
    }

    private fun createOverlay(
        ctx: Context,
        wm: WindowManager,
        useA11yType: Boolean,
        id: Long,
        winX: Int,
        winY: Int,
        winW: Int,
        winH: Int,
        padLeft: Int,
        padTop: Int,
        contentW: Int,
        contentH: Int,
        z: Int,
    ): FloatingWin? {
        // Outer container is fully TRANSPARENT so the 14dp resize touch halo is invisible!
        val container = FrameLayout(ctx).apply {
            setBackgroundColor(Color.TRANSPARENT)
        }
        val iv = ImageView(ctx).apply {
            setBackgroundColor(Color.argb(220, 20, 20, 20))
            elevation = 6f
            scaleType = ImageView.ScaleType.FIT_XY
            layoutParams = FrameLayout.LayoutParams(contentW, contentH).apply {
                leftMargin = padLeft
                topMargin = padTop
            }
        }
        container.addView(iv)

        val type = if (useA11yType) {
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
        } else {
            @Suppress("DEPRECATION")
            WindowManager.LayoutParams.TYPE_SYSTEM_ALERT
        }
        val params = WindowManager.LayoutParams(
            winW,
            winH,
            type,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            this.x = winX
            this.y = winY
        }

        val winObj = FloatingWin(
            id, wm, container, iv, params, z,
            padLeft, padTop, contentW, contentH,
        )

        // Forward touches (including the transparent outer resize halo!) directly back to PC.
        // Do NOT clamp nx/ny to 0..1: slight negative / >1 values land right on Windows'
        // real outer resize frame so users can effortlessly drag edges & corners!
        container.setOnTouchListener { _, ev ->
            val cw = winObj.contentW.coerceAtLeast(1).toDouble()
            val ch = winObj.contentH.coerceAtLeast(1).toDouble()
            val nx = ((ev.x - winObj.padLeft) / cw).coerceIn(-0.20, 1.20)
            val ny = ((ev.y - winObj.padTop) / ch).coerceIn(-0.20, 1.20)
            val typeStr = when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> "down"
                MotionEvent.ACTION_MOVE -> "move"
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> "up"
                else -> null
            }
            if (typeStr != null) {
                inputCallback?.invoke(
                    mapOf(
                        "id" to id,
                        "type" to typeStr,
                        "x" to nx,
                        "y" to ny,
                        "button" to 1,
                    )
                )
            }
            true
        }

        return try {
            if (padVisible) container.visibility = View.GONE
            wm.addView(container, params)
            winObj
        } catch (e: Exception) {
            Log.e(TAG, "addView failed for share window $id (a11y=$useA11yType): ${e.message}")
            NativeLogBridge.error("SHARE", "创建PC悬浮窗失败", "id=$id a11y=$useA11yType err=${e.message}")
            null
        }
    }
}

package com.screenconnect.client

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.provider.Settings
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.math.hypot
import kotlin.math.roundToInt

/** Non-focusable local tablet. Never receives input outside its visible bounds. */
class FloatingPad(
    private val context: Context,
    private val emit: (Map<String, Any>) -> Unit,
) {
    private var root: LinearLayout? = null
    private var manager: WindowManager? = null
    private var session = ""
    private var aspect = 1.0
    private var expanded = false
    private var large = false
    private var mode = 0
    private var x = -1
    private var y = -1
    private val labels = listOf("自动", "手指代笔", "触控", "橡皮", "仅真笔")
    private fun dp(value: Int) = (value * context.resources.displayMetrics.density).roundToInt()

    fun configure(id: String, ratio: Double): Boolean {
        if (session != id) {
            remove()
            session = id
            expanded = false
            mode = 0
        }
        aspect = ratio.coerceIn(0.1, 10.0)
        return refresh()
    }

    fun remove() {
        root?.let {
            cancel()
            runCatching { manager?.removeViewImmediate(it) }
        }
        root = null
        manager = null
    }

    fun refresh(): Boolean {
        remove()
        if (session.isEmpty()) return true
        val accessibility = AccessibilityServiceHelper.service
        if (accessibility == null && !Settings.canDrawOverlays(context)) return false
        val ctx = accessibility ?: context
        val wm = ctx.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val geo = OrientationMonitor.currentGeometry()
        val sw = geo.width
        val sh = geo.height
        val barHeight = dp(44)
        val maxWidth = minOf(sw - dp(24), (sw * if (large) .85 else .55).toInt().coerceAtLeast(dp(252)))
        val maxHeight = (sh * if (large) .72 else .46).toInt()
        val surfaceWidth = minOf(maxWidth, (maxHeight * aspect).toInt()).coerceAtLeast(1)
        val surfaceHeight = (surfaceWidth / aspect).roundToInt().coerceAtLeast(1)
        val width = if (expanded) maxOf(surfaceWidth, minOf(dp(244), maxWidth)) else barHeight
        val height = barHeight + if (expanded) surfaceHeight + dp(6) else 0
        val params = WindowManager.LayoutParams(
            width, height,
            if (accessibility != null) WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY
            else WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            title = "ScreenConnectPad"
        }
        fun place(left: Int, top: Int) {
            x = left.coerceIn(0, (sw - width - dp(8)).coerceAtLeast(0))
            y = top.coerceIn(0, (sh - height - dp(80)).coerceAtLeast(0))
            params.x = x
            params.y = y
        }
        place(if (x < 0) sw else x, if (y < 0) sh / 3 else y)
        val panel = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            background = GradientDrawable().apply {
                setColor(if (expanded) 0xf5232a3c.toInt() else 0xed175ecc.toInt())
                cornerRadius = dp(if (expanded) 14 else 22).toFloat()
                setStroke(dp(1), 0x66ffffff)
            }
            elevation = dp(5).toFloat()
        }
        val bar = LinearLayout(ctx)
        panel.addView(bar, width, barHeight)
        fun button(text: String, description: String, weight: Float, click: (TextView) -> Unit): TextView {
            val label = TextView(ctx).apply {
                this.text = text
                contentDescription = description
                gravity = Gravity.CENTER
                textSize = 13f
                setTextColor(Color.WHITE)
                setOnClickListener { click(this) }
            }
            bar.addView(label, LinearLayout.LayoutParams(0, barHeight, weight))
            return label
        }
        val grip = button(if (expanded) "⠿" else "笔", "拖动或切换数位板", 1f) {
            expanded = !expanded
            refresh()
        }
        var startX = 0f
        var startY = 0f
        var left = 0
        var top = 0
        var dragged = false
        val slop = ViewConfiguration.get(ctx).scaledTouchSlop
        grip.setOnTouchListener { view, e ->
            when (e.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    startX = e.rawX
                    startY = e.rawY
                    left = x
                    top = y
                    dragged = false
                }
                MotionEvent.ACTION_MOVE -> {
                    val dx = e.rawX - startX
                    val dy = e.rawY - startY
                    if (hypot(dx, dy) > slop) dragged = true
                    if (dragged) {
                        place(left + dx.roundToInt(), top + dy.roundToInt())
                        wm.updateViewLayout(panel, params)
                    }
                }
                MotionEvent.ACTION_UP -> if (!dragged) view.performClick()
            }
            true
        }
        if (expanded) {
            button(labels[mode], "切换输入方式", 2f) {
                cancel()
                mode = (mode + 1) % labels.size
                it.text = labels[mode]
            }
            button(if (large) "缩小" else "放大", "调整数位板尺寸", 1.3f) {
                large = !large
                refresh()
            }
            button("收起", "收起数位板", 1.3f) {
                expanded = false
                refresh()
            }
            panel.addView(Surface(ctx), surfaceWidth, surfaceHeight)
        }
        return runCatching {
            wm.addView(panel, params)
            root = panel
            manager = wm
            true
        }.getOrElse {
            Log.w("SC.Pad", "Cannot display floating pad", it)
            false
        }
    }

    private fun cancel() = emit(mapOf("session" to session, "phase" to "cancel"))

    private inner class Surface(ctx: Context) : View(ctx) {
        private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
        private var cursorX = -1f
        private var cursorY = -1f

        init {
            contentDescription = "数位板输入区"
            setBackgroundColor(0xff323d54.toInt())
        }

        override fun onDraw(canvas: Canvas) {
            paint.color = 0x66879ac2
            val step = dp(18).coerceAtLeast(1)
            for (ix in step / 2 until width step step) {
                for (iy in step / 2 until height step step) {
                    canvas.drawCircle(ix.toFloat(), iy.toFloat(), dp(1).toFloat(), paint)
                }
            }
            if (cursorX >= 0) {
                paint.color = 0xff87dcff.toInt()
                canvas.drawCircle(cursorX, cursorY, dp(5).toFloat(), paint)
            }
        }

        override fun onHoverEvent(event: MotionEvent): Boolean = forward(event)
        override fun onTouchEvent(event: MotionEvent): Boolean = forward(event)

        private fun forward(e: MotionEvent): Boolean {
            val phase = when (e.actionMasked) {
                MotionEvent.ACTION_DOWN, MotionEvent.ACTION_POINTER_DOWN -> "down"
                MotionEvent.ACTION_MOVE -> "move"
                MotionEvent.ACTION_UP, MotionEvent.ACTION_POINTER_UP -> "up"
                MotionEvent.ACTION_HOVER_ENTER, MotionEvent.ACTION_HOVER_MOVE -> "hover"
                MotionEvent.ACTION_HOVER_EXIT -> "exit"
                MotionEvent.ACTION_CANCEL -> "cancel"
                else -> return false
            }
            cursorX = if (phase in listOf("cancel", "exit", "up")) -1f else e.x
            cursorY = e.y
            invalidate()
            if (phase == "cancel") {
                cancel()
                return true
            }
            val indices = if (phase == "move") 0 until e.pointerCount else e.actionIndex..e.actionIndex
            for (i in indices) {
                emit(mapOf(
                    "session" to session, "phase" to phase, "mode" to mode,
                    "id" to e.getPointerId(i), "tool" to e.getToolType(i),
                    "x" to e.getX(i) / width, "y" to e.getY(i) / height,
                    "pressure" to e.getPressure(i), "orientation" to e.getOrientation(i),
                    "tilt" to e.getAxisValue(MotionEvent.AXIS_TILT, i), "buttons" to e.buttonState,
                ))
            }
            return true
        }
    }
}

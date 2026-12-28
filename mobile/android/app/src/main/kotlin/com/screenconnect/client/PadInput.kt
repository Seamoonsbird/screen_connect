package com.screenconnect.client

import android.os.Build
import android.os.SystemClock
import android.view.InputDevice
import android.view.InputEvent
import android.view.MotionEvent
import org.json.JSONObject

/**
 * Started by an authorized ADB shell, never by the app process. One stdin
 * stream for one scrcpy display. No listening socket, commands or display
 * selection in the data stream. Closing stdin releases any active gesture.
 */
@androidx.annotation.Keep
object PadInput {
    @JvmStatic
    fun main(args: Array<String>) {
        val display = args[0].toInt()
        val name = args[1]
        require(display > 0 && name.matches(Regex("ScreenConnect-Pad-[a-f0-9]{16}")))
        val dm = Class.forName("android.hardware.display.DisplayManagerGlobal")
        val global = dm.getMethod("getInstance").invoke(null)
        val getInfo = dm.getMethod("getDisplayInfo", Int::class.javaPrimitiveType)
        val info = requireNotNull(getInfo.invoke(global, display))
        require(info.javaClass.getField("name").get(info) == name)
        require(info.javaClass.getField("ownerUid").getInt(info) == 2000)
        val inputClass = Class.forName(if (Build.VERSION.SDK_INT >= 34)
            "android.hardware.input.InputManagerGlobal" else "android.hardware.input.InputManager")
        val manager = inputClass.getMethod("getInstance").invoke(null)
        val inject = inputClass.getMethod("injectInputEvent", InputEvent::class.java, Int::class.javaPrimitiveType)
        val target = MotionEvent::class.java.getMethod("setDisplayId", Int::class.javaPrimitiveType)
        val pad = Gesture { event ->
            target.invoke(event, display)
            check(inject.invoke(manager, event, 0) == true) { "Virtual display rejected input" }
        }
        println("PAD_READY")
        try {
            System.`in`.bufferedReader().forEachLine { line ->
                if (line.length <= 1024) pad.accept(JSONObject(line))
            }
        } finally {
            pad.cancel()
        }
    }

    private class Gesture(val inject: (MotionEvent) -> Unit) {
        private val properties = Array(10) { MotionEvent.PointerProperties() }
        private val coords = Array(10) { MotionEvent.PointerCoords() }
        private var count = 0
        private var downTime = 0L
        private var buttons = 0

        fun cancel() {
            if (count > 0) send(MotionEvent.ACTION_CANCEL)
            count = 0
        }

        fun accept(data: JSONObject) {
            val phase = data.getString("phase")
            if (phase == "cancel") return cancel()
            val id = data.getInt("id")
            if (id !in 0..31) return
            var slot = (0 until count).firstOrNull { properties[it].id == id } ?: -1
            val hover = phase == "hover" || phase == "exit"
            if (hover && count > 0) return
            if (phase == "down" || hover) {
                if (slot >= 0 || count >= properties.size) return
                if (count == 0) downTime = SystemClock.uptimeMillis()
                slot = count++
                properties[slot].id = id
                properties[slot].toolType = when (data.optString("tool")) {
                    "pen" -> MotionEvent.TOOL_TYPE_STYLUS
                    "eraser" -> MotionEvent.TOOL_TYPE_ERASER
                    else -> MotionEvent.TOOL_TYPE_FINGER
                }
            }
            if (slot < 0) return
            val pointer = slot shl MotionEvent.ACTION_POINTER_INDEX_SHIFT
            val action = when (phase) {
                "down" -> if (count == 1) MotionEvent.ACTION_DOWN else MotionEvent.ACTION_POINTER_DOWN or pointer
                "move" -> MotionEvent.ACTION_MOVE
                "up" -> if (count == 1) MotionEvent.ACTION_UP else MotionEvent.ACTION_POINTER_UP or pointer
                "hover" -> MotionEvent.ACTION_HOVER_MOVE
                "exit" -> MotionEvent.ACTION_HOVER_EXIT
                else -> return
            }
            coords[slot].apply {
                x = data.getDouble("x").toFloat()
                y = data.getDouble("y").toFloat()
                pressure = if (phase == "up" || hover) 0f else data.optDouble("pressure", 1.0).toFloat().coerceIn(0f, 1f)
                orientation = data.optDouble("orientation", 0.0).toFloat().coerceIn(-3.142f, 3.142f)
                setAxisValue(MotionEvent.AXIS_TILT, data.optDouble("tilt", 0.0).toFloat().coerceIn(0f, 1.571f))
                size = 0.04f
            }
            buttons = data.optInt("buttons") and (MotionEvent.BUTTON_STYLUS_PRIMARY or MotionEvent.BUTTON_STYLUS_SECONDARY)
            send(action)
            if (phase == "up" || hover) {
                count--
                for (i in slot until count) {
                    properties[i].copyFrom(properties[i + 1])
                    coords[i].copyFrom(coords[i + 1])
                }
            }
        }

        private fun send(action: Int) {
            val pen = properties[0].toolType != MotionEvent.TOOL_TYPE_FINGER
            val source = if (pen) InputDevice.SOURCE_STYLUS else InputDevice.SOURCE_TOUCHSCREEN
            val event = MotionEvent.obtain(downTime, SystemClock.uptimeMillis(), action, count,
                properties, coords, 0, buttons, 1f, 1f, 0, 0, source, 0)
            try {
                inject(event)
            } finally {
                event.recycle()
            }
        }
    }
}

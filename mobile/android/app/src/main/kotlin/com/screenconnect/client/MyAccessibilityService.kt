package com.screenconnect.client

import android.accessibilityservice.AccessibilityService
import android.content.Intent
import android.inputmethodservice.InputMethodService
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.util.Log
import android.view.KeyEvent
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.ExtractedTextRequest
import java.lang.ref.WeakReference

/**
 * Routes Kotlin native diagnostics directly into Android's in-app Log screen
 * (`AppLogger` via `screenconnect/native_log`) without needing flutter/logcat.
 */
object NativeLogBridge {
    @Volatile var sink: ((level: String, tag: String, title: String, detail: String) -> Unit)? = null

    fun info(tag: String, title: String, detail: String = "") {
        Log.i("SC.$tag", "$title $detail")
        sink?.invoke("info", tag, title, detail)
    }

    fun warn(tag: String, title: String, detail: String = "") {
        Log.w("SC.$tag", "$title $detail")
        sink?.invoke("warn", tag, title, detail)
    }

    fun error(tag: String, title: String, detail: String = "") {
        Log.e("SC.$tag", "$title $detail")
        sink?.invoke("error", tag, title, detail)
    }
}

/**
 * Accessibility service bound by ScreenConnectInjector for:
 *  1. Share-mode gesture dispatch (tap / longPress / drag / scroll / nav)
 *  2. Input-needed detection: detects BOTH any 3rd-party soft keyboard popping up
 *     (`AccessibilityWindowInfo.TYPE_INPUT_METHOD`) AND focused editable nodes
 *     (`FOCUS_INPUT`), reporting live text without changing default IME!
 *  3. Universal text injection (`ACTION_SET_TEXT`) that works with ANY default Android
 *     keyboard (Gboard / Sogou / Baidu / Honor) without switching default IME!
 */
class MyAccessibilityService : AccessibilityService() {

    companion object {
        private const val TAG = "SC.A11y"
        private val mainHandler = Handler(Looper.getMainLooper())
        @Volatile var focusListener: ((Boolean, String) -> Unit)? = null
        @Volatile private var lastActive: Boolean = false
        @Volatile private var lastText: String = ""
        @Volatile private var liveSyncScheduled: Boolean = false

        private val liveSyncRunnable = object : Runnable {
            override fun run() {
                liveSyncScheduled = false
                if (!lastActive) return
                // Prefer direct InputConnection text when ScreenConnectImeService is active
                // (works reliably even in WebViews, Flutter, WeChat, and after app clears box!).
                val imeText = ScreenConnectImeService.readLiveText()
                val freshText = if (imeText != null) {
                    imeText
                } else {
                    val node = findFocusedEditable()
                    if (node != null) {
                        runCatching { node.refresh() }
                        val t = readNodeText(node)
                        @Suppress("DEPRECATION")
                        node.recycle()
                        t
                    } else {
                        null
                    }
                }
                if (freshText != null && freshText != lastText) {
                    lastText = freshText
                    focusListener?.invoke(true, freshText)
                }
                if (lastActive) {
                    liveSyncScheduled = true
                    mainHandler.postDelayed(this, 350L)
                }
            }
        }

        private fun ensureLiveSyncTicker(active: Boolean) {
            if (active && !liveSyncScheduled) {
                liveSyncScheduled = true
                mainHandler.postDelayed(liveSyncRunnable, 350L)
            } else if (!active && liveSyncScheduled) {
                mainHandler.removeCallbacks(liveSyncRunnable)
                liveSyncScheduled = false
            }
        }

        /** Called by ScreenConnectImeService on onStartInput/onUpdateSelection/onFinishInput
         *  so PC's Win IME bar ALWAYS mirrors Android's real-time EditText text (even when
         *  cleared/modified on the phone or by the app!). */
        fun reportLiveImeState(active: Boolean, text: String) {
            mainHandler.post {
                val changedActive = active != lastActive
                if (changedActive || (active && text != lastText)) {
                    lastActive = active
                    lastText = if (active) text else ""
                    ensureLiveSyncTicker(active)
                    if (changedActive) {
                        NativeLogBridge.info("IME", "IME服务输入状态变化", "active=$active len=${lastText.length}")
                    }
                    focusListener?.invoke(active, lastText)
                }
            }
        }

        /** Dump all interactive Accessibility windows + their displayId/focus state
         *  into the Android in-app Log page to diagnose gesture/display focus bugs. */
        fun dumpWindowFocusDiagnostics(): String {
            val svc = AccessibilityServiceHelper.service ?: return "A11y未绑定"
            return runCatching {
                val wins = svc.windows ?: return "windows=null"
                wins.joinToString(" | ") { w ->
                    val disp = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) w.displayId else 0
                    val typeName = when (w.type) {
                        AccessibilityWindowInfo.TYPE_APPLICATION -> "APP"
                        AccessibilityWindowInfo.TYPE_INPUT_METHOD -> "IME"
                        AccessibilityWindowInfo.TYPE_SYSTEM -> "SYS"
                        AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY -> "A11Y_OVL"
                        else -> "T${w.type}"
                    }
                    "d=$disp $typeName foc=${w.isFocused} act=${w.isActive}"
                }
            }.getOrElse { "dumpErr=${it.message}" }
        }

        private fun findFocusedEditable(): AccessibilityNodeInfo? {
            val svc = AccessibilityServiceHelper.service ?: return null
            val root = svc.rootInActiveWindow ?: return null
            val focused = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
            if (focused != null && focused.isEditable) {
                return focused
            }
            @Suppress("DEPRECATION")
            focused?.recycle()
            return null
        }

        private fun readNodeText(node: AccessibilityNodeInfo): String {
            // Avoid leaking password bullets or hint placeholder text
            if (node.isPassword) return ""
            val raw = node.text?.toString() ?: ""
            val hint = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                node.hintText?.toString() ?: ""
            } else {
                ""
            }
            return if (raw.isNotEmpty() && raw == hint) "" else raw
        }

        /** Append or insert text into the currently focused Android input box via Accessibility. */
        fun injectTextViaAccessibility(text: String): Boolean {
            if (text.isEmpty()) return false
            val svc = AccessibilityServiceHelper.service ?: return false
            mainHandler.post {
                val node = findFocusedEditable()
                if (node == null) {
                    Log.w(TAG, "injectTextViaAccessibility: no focused editable node")
                    return@post
                }
                try {
                    val existing = readNodeText(node)
                    val selStart = node.textSelectionStart
                    val selEnd = node.textSelectionEnd
                    val (updated, newCursor) = if (selStart in 0..existing.length && selEnd in selStart..existing.length) {
                        val next = existing.substring(0, selStart) + text + existing.substring(selEnd)
                        next to (selStart + text.length)
                    } else {
                        val next = existing + text
                        next to next.length
                    }
                    val args = Bundle().apply {
                        putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, updated)
                    }
                    val ok = node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
                    if (ok) {
                        val selArgs = Bundle().apply {
                            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, newCursor)
                            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, newCursor)
                        }
                        node.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selArgs)
                        lastText = updated
                        focusListener?.invoke(true, updated)
                    } else {
                        Log.w(TAG, "ACTION_SET_TEXT rejected by target EditText")
                    }
                } finally {
                    @Suppress("DEPRECATION")
                    node.recycle()
                }
            }
            return true
        }

        /** Handle Backspace / Enter / Space on the currently focused EditText via Accessibility. */
        fun sendSpecialKeyViaAccessibility(name: String): Boolean {
            val svc = AccessibilityServiceHelper.service ?: return false
            mainHandler.post {
                if (name == "Escape") {
                    svc.performGlobalAction(GLOBAL_ACTION_BACK)
                    return@post
                }
                val node = findFocusedEditable() ?: return@post
                try {
                    when (name) {
                        "Backspace" -> {
                            val existing = readNodeText(node)
                            if (existing.isEmpty()) return@post
                            val selStart = node.textSelectionStart
                            val selEnd = node.textSelectionEnd
                            val (updated, newCursor) = if (selStart in 0..existing.length && selEnd in selStart..existing.length) {
                                if (selEnd > selStart) {
                                    (existing.substring(0, selStart) + existing.substring(selEnd)) to selStart
                                } else if (selStart > 0) {
                                    (existing.substring(0, selStart - 1) + existing.substring(selStart)) to (selStart - 1)
                                } else {
                                    existing to 0
                                }
                            } else {
                                existing.dropLast(1) to (existing.length - 1)
                            }
                            val args = Bundle().apply {
                                putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, updated)
                            }
                            if (node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
                                val selArgs = Bundle().apply {
                                    putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, newCursor)
                                    putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, newCursor)
                                }
                                node.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selArgs)
                                lastText = updated
                                focusListener?.invoke(true, updated)
                            }
                        }
                        "Space" -> injectTextViaAccessibility(" ")
                        "Enter" -> {
                            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                                val ok = node.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)
                                if (!ok) injectTextViaAccessibility("\n")
                            } else {
                                injectTextViaAccessibility("\n")
                            }
                        }
                    }
                } finally {
                    @Suppress("DEPRECATION")
                    node.recycle()
                }
            }
            return true
        }
    }

    override fun onServiceConnected() {
        super.onServiceConnected()
        AccessibilityServiceHelper.bind(this)
        ScreenConnectInjector.get(this).onAccessibilityConnected()
        NativeLogBridge.info("A11Y", "无障碍服务已连接", dumpWindowFocusDiagnostics())
    }

    private fun evaluateInputState(eventSource: AccessibilityNodeInfo?, forceEmitActive: Boolean = false) {
        val imeVisible = runCatching {
            windows?.any { it.type == AccessibilityWindowInfo.TYPE_INPUT_METHOD } == true
        }.getOrDefault(false)

        var editableNode: AccessibilityNodeInfo? = null
        var ownedNode = false
        if (eventSource?.isEditable == true) {
            editableNode = eventSource
        } else {
            editableNode = findFocusedEditable()
            ownedNode = editableNode != null
        }

        val imeLiveText = ScreenConnectImeService.readLiveText()
        val active = imeVisible || (editableNode != null) || (imeLiveText != null)
        val text = when {
            imeLiveText != null -> imeLiveText
            editableNode != null -> {
                runCatching { editableNode.refresh() }
                readNodeText(editableNode)
            }
            else -> ""
        }
        if (ownedNode) {
            @Suppress("DEPRECATION")
            editableNode?.recycle()
        }

        val shouldEmit = active != lastActive || (active && text != lastText) || (active && forceEmitActive)
        if (shouldEmit) {
            val changedActive = active != lastActive
            lastActive = active
            lastText = text
            ensureLiveSyncTicker(active)
            if (changedActive) {
                NativeLogBridge.info("IME", "安卓输入状态变化", "active=$active imeWindow=$imeVisible")
            }
            focusListener?.invoke(active, text)
        }
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (event == null) return
        when (event.eventType) {
            AccessibilityEvent.TYPE_VIEW_FOCUSED,
            AccessibilityEvent.TYPE_VIEW_CLICKED -> {
                val src = event.source
                // Re-emit focus when user explicitly taps/focuses an editable Android field
                // so PC's focus mutex flips back to Android even if lastActive was already true!
                evaluateInputState(src, forceEmitActive = (src?.isEditable == true))
                @Suppress("DEPRECATION")
                src?.recycle()
            }
            AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED,
            AccessibilityEvent.TYPE_VIEW_TEXT_SELECTION_CHANGED,
            AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED,
            AccessibilityEvent.TYPE_WINDOWS_CHANGED -> {
                val src = event.source
                evaluateInputState(src, forceEmitActive = false)
                @Suppress("DEPRECATION")
                src?.recycle()
            }
        }
    }

    override fun onInterrupt() {}

    override fun onUnbind(intent: Intent?): Boolean {
        ScreenConnectInjector.get(this).onAccessibilityDisconnected()
        AccessibilityServiceHelper.unbind()
        lastActive = false
        lastText = ""
        ensureLiveSyncTicker(false)
        NativeLogBridge.warn("A11Y", "无障碍服务已解绑")
        return super.onUnbind(intent)
    }
}

/**
 * Backup / Win-IME-compatible InputMethodService:
 *  - Commits text & special keys directly into any focused Android EditText (including
 *    WebViews, games, and Flutter apps where Accessibility ACTION_SET_TEXT may be ignored).
 *  - Continuously reads LIVE text from `currentInputConnection.getExtractedText()` on
 *    `onStartInput`, `onUpdateSelection`, `commitText`, and `deleteSurroundingText` so
 *    Windows' top-center Win IME bar ALWAYS mirrors Android's real-time text (never stale!).
 */
class ScreenConnectImeService : InputMethodService() {

    companion object {
        private val mainHandler = Handler(Looper.getMainLooper())
        @Volatile private var activeRef: WeakReference<ScreenConnectImeService>? = null
        @Volatile private var inputActive: Boolean = false

        private fun isPasswordEditor(info: EditorInfo?): Boolean {
            if (info == null) return false
            val cls = info.inputType and InputType.TYPE_MASK_CLASS
            val variation = info.inputType and InputType.TYPE_MASK_VARIATION
            return (cls == InputType.TYPE_CLASS_TEXT && (
                variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
                variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD ||
                variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD
            )) || (cls == InputType.TYPE_CLASS_NUMBER && variation == InputType.TYPE_NUMBER_VARIATION_PASSWORD)
        }

        /** Query real-time full text of the focused Android EditText via InputConnection.
         *  Returns null when ScreenConnectImeService is not actively bound to an editor. */
        fun readLiveText(): String? {
            if (!inputActive) return null
            val svc = activeRef?.get() ?: return null
            val ic = svc.currentInputConnection ?: return null
            if (isPasswordEditor(svc.currentInputEditorInfo)) return ""
            return runCatching {
                val req = ExtractedTextRequest().apply {
                    hintMaxChars = 4096
                    hintMaxLines = 32
                }
                ic.getExtractedText(req, 0)?.text?.toString()
                    ?: run {
                        val before = ic.getTextBeforeCursor(2048, 0)?.toString() ?: ""
                        val after = ic.getTextAfterCursor(2048, 0)?.toString() ?: ""
                        before + after
                    }
            }.getOrNull()
        }

        private fun pushLiveTextDelayed(delayMs: Long = 40L) {
            mainHandler.postDelayed({
                val txt = readLiveText()
                if (txt != null) {
                    MyAccessibilityService.reportLiveImeState(true, txt)
                }
            }, delayMs)
        }

        fun commitIfActive(text: String): Boolean {
            if (text.isEmpty()) return false
            val svc = activeRef?.get() ?: return false
            if (svc.currentInputConnection == null) return false
            mainHandler.post {
                activeRef?.get()?.currentInputConnection?.commitText(text, 1)
                pushLiveTextDelayed(35L)
            }
            return true
        }

        fun sendSpecialKeyIfActive(name: String): Boolean {
            val svc = activeRef?.get() ?: return false
            if (svc.currentInputConnection == null) return false
            mainHandler.post {
                val ic = activeRef?.get()?.currentInputConnection ?: return@post
                when (name) {
                    "Backspace" -> ic.deleteSurroundingText(1, 0)
                    "Enter" -> {
                        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_ENTER))
                        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, KeyEvent.KEYCODE_ENTER))
                    }
                    "Space" -> ic.commitText(" ", 1)
                    "Tab" -> {
                        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_TAB))
                        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, KeyEvent.KEYCODE_TAB))
                    }
                    "Escape" -> {
                        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_ESCAPE))
                        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, KeyEvent.KEYCODE_ESCAPE))
                    }
                    "ArrowUp" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_UP))
                    "ArrowDown" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_DOWN))
                    "ArrowLeft" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_LEFT))
                    "ArrowRight" -> ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_DPAD_RIGHT))
                }
                pushLiveTextDelayed(45L)
            }
            return true
        }

        fun performActionIfActive(action: Int): Boolean {
            val svc = activeRef?.get() ?: return false
            if (svc.currentInputConnection == null) return false
            mainHandler.post {
                activeRef?.get()?.currentInputConnection?.performEditorAction(action)
                pushLiveTextDelayed(60L)
            }
            return true
        }
    }

    override fun onCreate() {
        super.onCreate()
        activeRef = WeakReference(this)
    }

    override fun onDestroy() {
        inputActive = false
        if (activeRef?.get() === this) {
            activeRef = null
        }
        MyAccessibilityService.reportLiveImeState(false, "")
        super.onDestroy()
    }

    override fun onStartInput(attribute: EditorInfo?, restarting: Boolean) {
        super.onStartInput(attribute, restarting)
        activeRef = WeakReference(this)
        val hasInput = attribute != null && attribute.inputType != InputType.TYPE_NULL
        inputActive = hasInput
        if (hasInput) {
            val live = readLiveText() ?: ""
            MyAccessibilityService.reportLiveImeState(true, live)
            pushLiveTextDelayed(80L)
        } else {
            MyAccessibilityService.reportLiveImeState(false, "")
        }
    }

    override fun onStartInputView(info: EditorInfo?, restarting: Boolean) {
        super.onStartInputView(info, restarting)
        activeRef = WeakReference(this)
        inputActive = true
        val live = readLiveText() ?: ""
        MyAccessibilityService.reportLiveImeState(true, live)
    }

    override fun onUpdateSelection(
        oldSelStart: Int,
        oldSelEnd: Int,
        newSelStart: Int,
        newSelEnd: Int,
        candidatesStart: Int,
        candidatesEnd: Int,
    ) {
        super.onUpdateSelection(
            oldSelStart, oldSelEnd, newSelStart, newSelEnd, candidatesStart, candidatesEnd
        )
        if (inputActive) {
            val live = readLiveText()
            if (live != null) {
                MyAccessibilityService.reportLiveImeState(true, live)
            }
        }
    }

    override fun onFinishInput() {
        inputActive = false
        MyAccessibilityService.reportLiveImeState(false, "")
        super.onFinishInput()
    }
}

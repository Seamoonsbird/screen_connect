import 'dart:async';

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';

import '../../services/input_bridge.dart';

enum PadTool {
  automatic('自动', Icons.auto_fix_high),
  pen('手指代笔', Icons.edit),
  touch('触控', Icons.pan_tool_alt_outlined),
  eraser('橡皮', Icons.auto_fix_normal),
  penOnly('仅真笔', Icons.draw_outlined);

  const PadTool(this.label, this.icon);
  final String label;
  final IconData icon;
}

typedef PadSend = void Function(Map<String, Object> packet);

/// Converts full-screen and floating input into a single coherent Android gesture.
/// Never change tool type in place during an active stroke.
class PadGestures {
  PadGestures(this.send);
  final PadSend send;
  PadTool tool = PadTool.automatic;
  final _points = <int, Map<String, Object>>{};
  int? _pen;
  bool _multi = false;
  Timer? _delay;

  void cancel() {
    _delay?.cancel();
    if (_points.isNotEmpty && _delay == null) send({'phase': 'cancel'});
    _delay = null;
    _points.clear();
    _pen = null;
    _multi = false;
  }

  void input(PointerEvent e, Size size, String phase) {
    if (size.isEmpty) return;
    final range = e.pressureMax - e.pressureMin;
    _sample(
      pointer: e.pointer,
      phase: phase,
      kind: e.kind,
      x: e.localPosition.dx / size.width,
      y: e.localPosition.dy / size.height,
      pressure: range > 0 ? (e.pressure - e.pressureMin) / range : e.pressure,
      tilt: e.tilt,
      orientation: e.orientation,
      buttons: (e.buttons & kPrimaryStylusButton != 0 ? 32 : 0) |
          (e.buttons & kSecondaryStylusButton != 0 ? 64 : 0),
    );
  }

  void floatingInput(Map<String, dynamic> data) {
    if (data['phase'] == 'cancel') return cancel();
    final next = PadTool.values[data['mode'] as int];
    if (tool != next) {
      cancel();
      tool = next;
    }
    _sample(
      pointer: data['id'] as int,
      phase: data['phase'] as String,
      kind: switch (data['tool']) {
        2 => PointerDeviceKind.stylus,
        4 => PointerDeviceKind.invertedStylus,
        _ => PointerDeviceKind.touch,
      },
      x: data['x'] as double,
      y: data['y'] as double,
      pressure: data['pressure'] as double,
      tilt: data['tilt'] as double,
      orientation: data['orientation'] as double,
      buttons: data['buttons'] as int,
    );
  }

  void _sample({
    required int pointer,
    required String phase,
    required PointerDeviceKind kind,
    required double x,
    required double y,
    required double pressure,
    required double tilt,
    required double orientation,
    required int buttons,
  }) {
    if (phase == 'cancel') return cancel();
    final isPen = kind == PointerDeviceKind.stylus ||
        kind == PointerDeviceKind.invertedStylus;
    if (!isPen && (_pen != null || tool == PadTool.penOnly)) return;
    if (isPen && phase == 'down') {
      cancel();
      _pen = pointer;
    }
    final prev = _points[pointer];
    final hover = phase == 'hover' || phase == 'exit';
    if (hover && (!isPen || _points.isNotEmpty || tool == PadTool.touch)) {
      return;
    }
    if (!hover && phase != 'down' && prev == null) return;

    if (phase == 'down' && _points.isNotEmpty && !_multi) {
      _multi = true;
      if (_points.values.first['tool'] != 'finger') {
        // The second finger converts simulated ink into a pinch. A short
        // grace period avoids leaving a dot when both fingers land together.
        if (_delay == null) send({'phase': 'cancel'});
        _delay?.cancel();
        _delay = null;
        final first = _points.entries.first;
        final touch = {...first.value, 'tool': 'finger', 'phase': 'down'};
        _points[first.key] = touch;
        send(touch);
      }
    }

    final outputTool = _multi || tool == PadTool.touch
        ? 'finger'
        : tool == PadTool.eraser || kind == PointerDeviceKind.invertedStylus
            ? 'eraser'
            : isPen || tool == PadTool.pen
                ? 'pen'
                : 'finger';
    var id = prev?['id'] as int? ?? 0;
    if (prev == null) {
      final used = _points.values.map((p) => p['id']).toSet();
      while (used.contains(id)) {
        id++;
      }
      if (id >= 10) return;
    }
    final packet = <String, Object>{
      'id': id,
      'phase': phase,
      'tool': outputTool,
      'x': x.clamp(0.0, 1.0),
      'y': y.clamp(0.0, 1.0),
      'pressure': isPen ? pressure.clamp(0.0, 1.0) : 1.0,
      'tilt': tilt,
      'orientation': orientation,
      'buttons': isPen ? buttons & 96 : 0,
    };
    if (hover) return send(packet);
    _points[pointer] = packet;
    if (phase == 'down' && !isPen && outputTool != 'finger') {
      _delay = Timer(const Duration(milliseconds: 75), () {
        _delay = null;
        send(packet);
      });
      return;
    }
    if (_delay != null && prev != null) {
      _delay!.cancel();
      _delay = null;
      send({...prev, 'phase': 'down'});
    }
    send(packet);
    if (phase == 'up') {
      _points.remove(pointer);
      if (_points.isEmpty) {
        _multi = false;
        _pen = null;
      }
    }
  }
}

class PadScreen extends StatefulWidget {
  const PadScreen({
    super.key,
    required this.aspect,
    required this.name,
    required this.send,
    required this.minimize,
    required this.restore,
  });
  final double aspect;
  final String name;
  final PadSend send;
  final VoidCallback minimize;
  final VoidCallback restore;

  @override
  State<PadScreen> createState() => _PadScreenState();
}

class _PadScreenState extends State<PadScreen> with WidgetsBindingObserver {
  late final PadGestures gestures = PadGestures(widget.send);
  final _cursor = ValueNotifier<Offset?>(null);

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    InputBridge.setPadVisible(true);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // The first down on the virtual display may take window focus while
    // the pad is still fully visible and receiving MotionEvents.
    if (state == AppLifecycleState.inactive) return;
    final visible = state == AppLifecycleState.resumed;
    if (!visible) gestures.cancel();
    InputBridge.setPadVisible(visible);
  }

  Size? _surface;

  @override
  void didUpdateWidget(PadScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.aspect != widget.aspect) gestures.cancel();
  }

  @override
  void dispose() {
    gestures.cancel();
    _cursor.dispose();
    WidgetsBinding.instance.removeObserver(this);
    InputBridge.setPadVisible(false);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (popped, _) {
        if (!popped) widget.minimize();
      },
      child: Scaffold(
        appBar: AppBar(
          leading: IconButton(
            icon: const Icon(Icons.expand_more),
            tooltip: '收起数位板',
            onPressed: widget.minimize,
          ),
          title: Text(
            '数位板 · ${widget.name}',
            style: const TextStyle(fontSize: 16),
          ),
          actions: [
            TextButton(onPressed: widget.restore, child: const Text('移回本机')),
          ],
        ),
        body: SafeArea(
          child: Column(
            children: [
              SingleChildScrollView(
                scrollDirection: Axis.horizontal,
                child: Row(
                  children: [
                    for (final option in PadTool.values)
                      Padding(
                        padding: const EdgeInsets.symmetric(horizontal: 4),
                        child: ChoiceChip(
                          showCheckmark: false,
                          avatar: Icon(option.icon, size: 18),
                          label: Text(option.label),
                          selected: gestures.tool == option,
                          onSelected: (_) => setState(() {
                            gestures.cancel();
                            gestures.tool = option;
                            _cursor.value = null;
                          }),
                        ),
                      ),
                  ],
                ),
              ),
              Expanded(
                child: Padding(
                  padding: const EdgeInsets.all(12),
                  child: Center(
                    child: AspectRatio(
                      aspectRatio: widget.aspect,
                      child: LayoutBuilder(
                        builder: (context, constraints) {
                          if (_surface != constraints.biggest) {
                            gestures.cancel();
                            _surface = constraints.biggest;
                          }
                          void input(PointerEvent e, String phase) {
                            gestures.input(e, constraints.biggest, phase);
                            _cursor.value =
                                ['up', 'exit', 'cancel'].contains(phase)
                                    ? null
                                    : e.localPosition;
                          }

                          return MouseRegion(
                            onExit: (e) => input(e, 'exit'),
                            child: Listener(
                              behavior: HitTestBehavior.opaque,
                              onPointerDown: (e) => input(e, 'down'),
                              onPointerMove: (e) => input(e, 'move'),
                              onPointerHover: (e) => input(e, 'hover'),
                              onPointerUp: (e) => input(e, 'up'),
                              onPointerCancel: (e) => input(e, 'cancel'),
                              child:
                                  CustomPaint(painter: _Grid(_cursor, colors)),
                            ),
                          );
                        },
                      ),
                    ),
                  ),
                ),
              ),
              Padding(
                padding: const EdgeInsets.fromLTRB(14, 0, 14, 8),
                child: Text(
                  switch (gestures.tool) {
                    PadTool.automatic => '看电脑窗口操作 · 真笔书写，手指触控，双指缩放',
                    PadTool.pen => '单指模拟固定压力的笔 · 双指缩放',
                    PadTool.eraser => '单指或真笔模拟橡皮 · 需应用支持',
                    PadTool.touch => '笔和手指均作为普通触控 · 支持双指手势',
                    PadTool.penOnly => '仅接收手写笔，忽略手指和手掌',
                  },
                  style: Theme.of(context).textTheme.bodySmall,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

class _Grid extends CustomPainter {
  _Grid(this.cursor, this.colors) : super(repaint: cursor);
  final ValueNotifier<Offset?> cursor;
  final ColorScheme colors;
  @override
  void paint(Canvas canvas, Size size) {
    final rect =
        RRect.fromRectAndRadius(Offset.zero & size, const Radius.circular(14));
    canvas.drawRRect(rect, Paint()..color = colors.surfaceContainer);
    canvas.drawRRect(
      rect,
      Paint()
        ..color = colors.outlineVariant
        ..style = PaintingStyle.stroke,
    );
    final dot = Paint()..color = colors.outlineVariant;
    for (double x = 16; x < size.width - 8; x += 24) {
      for (double y = 16; y < size.height - 8; y += 24) {
        canvas.drawCircle(Offset(x, y), 1.2, dot);
      }
    }
    if (cursor.value != null) {
      canvas.drawCircle(cursor.value!, 6, Paint()..color = colors.primary);
    }
  }

  @override
  bool shouldRepaint(_Grid oldDelegate) => oldDelegate.colors != colors;
}

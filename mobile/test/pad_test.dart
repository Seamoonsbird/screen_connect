import 'dart:ui' show Size;

import 'package:flutter/gestures.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:screenconnect/ui/screens/pad_screen.dart';

void main() {
  const area = Size(200, 100);
  late List<Map<String, Object>> sent;
  late PadGestures pad;

  setUp(() {
    sent = [];
    pad = PadGestures(sent.add);
  });
  tearDown(() => pad.cancel());

  test('floating surface preserves stylus attributes and cancels on collapse',
      () {
    final point = {
      'phase': 'down',
      'mode': 0,
      'tool': 2,
      'id': 8,
      'x': .25,
      'y': 1.1,
      'pressure': .42,
      'tilt': .1,
      'orientation': .2,
      'buttons': 33,
    };
    pad.floatingInput(point);
    expect(sent.single['tool'], 'pen');
    expect(sent.single['buttons'], 32);
    expect(sent.single['pressure'], .42);
    expect(sent.single['y'], 1.0);
    pad.floatingInput({'phase': 'cancel'});
    expect(sent.last['phase'], 'cancel');
    pad.floatingInput({...point, 'mode': 2});
    expect(sent.last['tool'], 'finger');
    pad.floatingInput({...point, 'mode': 4, 'tool': 1});
    expect(sent.last['phase'], 'cancel');
  });

  test('stylus keeps pressure, tilt and button and rejects palm contact', () {
    pad.input(
      const PointerDownEvent(
        pointer: 1,
        kind: PointerDeviceKind.stylus,
        pressure: .42,
        position: Offset(100, 25),
        tilt: .25,
        buttons: kPrimaryStylusButton,
      ),
      area,
      'down',
    );
    pad.input(const PointerDownEvent(pointer: 2), area, 'down');
    final p = sent.single;
    expect(p['tool'], 'pen');
    expect(p['pressure'], .42);
    expect(p['tilt'], .25);
    expect(p['buttons'], 32);
    expect(p['x'], .5);
    expect(p['y'], .25);
  });

  test('pen-only ignores fingers, inverted pen maps to eraser', () {
    pad.tool = PadTool.penOnly;
    pad.input(const PointerDownEvent(pointer: 1), area, 'down');
    pad.input(
      const PointerDownEvent(
        pointer: 2,
        kind: PointerDeviceKind.invertedStylus,
      ),
      area,
      'down',
    );
    expect(sent.single['tool'], 'eraser');
  });

  test('simulated pen sends a whole tap and fixed pressure', () {
    pad.tool = PadTool.pen;
    pad.input(const PointerDownEvent(pointer: 21, pressure: .2), area, 'down');
    pad.input(const PointerUpEvent(pointer: 21), area, 'up');
    expect(sent.map((e) => e['phase']), ['down', 'up']);
    expect(sent.first['tool'], 'pen');
    expect(sent.first['pressure'], 1.0);
  });

  test('simulated pen becomes two fingers without leaving a dot', () {
    pad.tool = PadTool.pen;
    pad.input(const PointerDownEvent(pointer: 47), area, 'down');
    pad.input(const PointerDownEvent(pointer: 49), area, 'down');
    pad.input(const PointerUpEvent(pointer: 47), area, 'up');
    pad.input(const PointerMoveEvent(pointer: 49), area, 'move');
    expect(sent.map((e) => e['tool']), everyElement('finger'));
    expect(sent.map((e) => e['id']), [0, 1, 0, 1]);
    pad.cancel();
    expect(sent.last['phase'], 'cancel');
  });

  test('second touch cancels ink already in progress', () {
    pad.tool = PadTool.eraser;
    pad.input(const PointerDownEvent(pointer: 7), area, 'down');
    pad.input(const PointerMoveEvent(pointer: 7), area, 'move');
    pad.input(const PointerDownEvent(pointer: 8), area, 'down');
    expect(
      sent.map((e) => e['phase']),
      ['down', 'move', 'cancel', 'down', 'down'],
    );
    expect(sent.first['tool'], 'eraser');
    expect(sent.last['tool'], 'finger');
  });

  test('touch mode converts a pen to ordinary touch', () {
    pad.tool = PadTool.touch;
    pad.input(
      const PointerDownEvent(pointer: 9, kind: PointerDeviceKind.stylus),
      area,
      'down',
    );
    expect(sent.single['tool'], 'finger');
  });
}

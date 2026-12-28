// Smoke test: verify session state helpers compile and behave.
import 'package:flutter_test/flutter_test.dart';

import 'package:screenconnect/main.dart';

void main() {
  test('session defaults', () {
    expect(session.mode, ConnectMode.closed);
    expect(session.connected, isFalse);
  });

  test('phone frames are allowed only for connected share and phone mirror', () {
    final s = Session()..mode = ConnectMode.share;
    expect(s.canSendPhoneFrames, isFalse);
    s.connected = true;
    for (final mode in [ConnectMode.share, ConnectMode.phoneMirror]) {
      s.mode = mode;
      expect(s.canSendPhoneFrames, isTrue);
    }
    for (final mode in [ConnectMode.closed, ConnectMode.extend, ConnectMode.pcMirror]) {
      s.mode = mode;
      expect(s.canSendPhoneFrames, isFalse);
    }
  });

  test('session supports notification', () {
    var notified = 0;
    session.addListener(() => notified++);
    session.mode = ConnectMode.pcMirror;
    session.notifyListeners();
    expect(notified, greaterThanOrEqualTo(1));
  });
}

import 'package:flutter/material.dart';

import '../../main.dart' show session;
import '../../services/input_bridge.dart';

/// Streaming parameters settings screen (synchronized bidirectionally with PC).
/// Organized into 3 clean adaptive resolution/FPS groups + Windows DPI:
///   1. 虚拟屏幕（独立 · 拓展/共享）+ Windows DPI 缩放
///   2. 电脑 → 安卓设备串流（自动取最小值 ≤ 虚拟屏/安卓设备/源屏）
///   3. 安卓设备 → 电脑串流（独立 · 主镜像≤设备，应用流转可超设备）
class SettingsScreen extends StatefulWidget {
  const SettingsScreen({super.key});

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  Map<String, dynamic> _nativeStatus = const {};

  static const _vddResItems = [
    ('720p', '720p'),
    ('1080p', '1080p'),
    ('1440p', '1440p (2K)'),
    ('2160p', '2160p (4K)'),
  ];

  static const _streamResItems = [
    ('native', '原生分辨率'),
    ('360p', '360p'),
    ('540p', '540p'),
    ('720p', '720p'),
    ('1080p', '1080p'),
    ('1440p', '1440p (2K)'),
    ('2160p', '2160p (4K)'),
  ];

  static const _dpiItems = [
    (0, '自动（跟随系统）'),
    (100, '100%'),
    (125, '125%'),
    (150, '150%'),
    (175, '175%'),
    (200, '200%'),
    (225, '225%'),
    (250, '250%'),
  ];

  static const _vddFpsOptions = [24, 30, 60, 90, 120, 144, 165, 240];

  @override
  void initState() {
    super.initState();
    _loadStatus();
  }

  Future<void> _loadStatus() async {
    final s = await InputBridge.streamStatus();
    if (mounted) setState(() => _nativeStatus = s);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('串流参数设置')),
      body: ListenableBuilder(
        listenable: session,
        builder: (context, _) {
          final rdpOk = _nativeStatus['rdpLoaded'] == true;
          final mlOk = _nativeStatus['moonlightLoaded'] == true;
          final isRunning = session.connected && session.mode != 'closed';
          final isMoonlightRunning = isRunning && session.protocol == 'moonlight';
          final vddResVal = _vddResItems.any((e) => e.$1 == session.vddResolution)
              ? session.vddResolution
              : '1080p';
          final vddFpsVal = _vddFpsOptions.contains(session.vddFps)
              ? session.vddFps
              : 60;
          final dpiVal = _dpiItems.any((e) => e.$1 == session.pcToAndroidDpi)
              ? session.pcToAndroidDpi
              : 0;
          final pc2aResVal =
              _streamResItems.any((e) => e.$1 == session.resolutionTier)
                  ? session.resolutionTier
                  : 'native';
          final a2pcResVal =
              _streamResItems.any((e) => e.$1 == session.androidToPcResolution)
                  ? session.androidToPcResolution
                  : '1080p';

          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              if (isRunning) ...[
                Card(
                  elevation: 0,
                  color: Theme.of(context).colorScheme.secondaryContainer,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                  child: Padding(
                    padding: const EdgeInsets.all(12),
                    child: Row(
                      children: [
                        Icon(
                          Icons.lock_outline,
                          size: 18,
                          color: Theme.of(context).colorScheme.onSecondaryContainer,
                        ),
                        const SizedBox(width: 8),
                        Expanded(
                          child: Text(
                            '当前正在运行（${session.mode}）：协议、编码格式与投屏方式已锁定，请先切回「关闭」模式再修改。',
                            style: TextStyle(
                              fontSize: 12.5,
                              color: Theme.of(context)
                                  .colorScheme
                                  .onSecondaryContainer,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
                const SizedBox(height: 12),
              ],

              // 1. Virtual Display (Independent) + Windows DPI
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(
                      color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('虚拟屏幕（独立 · 拓展 / 共享模式）',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 4),
                      Text(
                        '虚拟屏分辨率与刷新率按安卓设备实际比例自适应计算，DPI 缩放仅作用于拓展/共享虚拟屏。',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      const SizedBox(height: 10),
                      Row(
                        children: [
                          const Text('虚拟屏分辨率档位'),
                          const Spacer(),
                          DropdownButton<String>(
                            value: vddResVal,
                            items: [
                              for (final (v, label) in _vddResItems)
                                DropdownMenuItem(value: v, child: Text(label)),
                            ],
                            onChanged: isMoonlightRunning
                                ? null
                                : (v) {
                                    if (v != null) {
                                      session.pushStreamParams(
                                          newVddResolution: v);
                                    }
                                  },
                          ),
                        ],
                      ),
                      Row(
                        children: [
                          const Text('虚拟屏刷新率'),
                          const Spacer(),
                          DropdownButton<int>(
                            value: vddFpsVal,
                            items: [
                              for (final hz in _vddFpsOptions)
                                DropdownMenuItem(
                                    value: hz, child: Text('$hz Hz')),
                            ],
                            onChanged: isMoonlightRunning
                                ? null
                                : (v) {
                                    if (v != null) {
                                      session.pushStreamParams(newVddFps: v);
                                    }
                                  },
                          ),
                        ],
                      ),
                      Row(
                        children: [
                          const Text('Windows DPI 缩放'),
                          const Spacer(),
                          DropdownButton<int>(
                            value: dpiVal,
                            items: [
                              for (final (v, label) in _dpiItems)
                                DropdownMenuItem(value: v, child: Text(label)),
                            ],
                            onChanged: (v) {
                              if (v != null) {
                                session.pushStreamParams(
                                    newPcToAndroidDpi: v);
                              }
                            },
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 16),

              // 2. PC -> Android Device Streaming
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(
                      color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('电脑 → 安卓设备串流（自动取最小值 ≤ 虚拟屏）',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 4),
                      Text(
                        '实际分辨率取 min(安卓设备、设定档位、源屏/虚拟屏)，实际帧率取 min(设定帧率、源屏刷新率)。',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      const SizedBox(height: 10),
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(
                              value: 'rdp', label: Text('RDP (IronRDP)')),
                          ButtonSegment(
                              value: 'moonlight', label: Text('Moonlight')),
                        ],
                        selected: {session.protocol},
                        onSelectionChanged: isRunning
                            ? null
                            : (s) =>
                                session.pushStreamParams(newProtocol: s.first),
                      ),
                      const SizedBox(height: 8),
                      Text(
                        '原生引擎状态：RDP(${rdpOk ? "已加载" : "未加载"}) · '
                        'Moonlight(${mlOk ? "已加载" : "未加载"})',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      if (session.moonlightPin != null) ...[
                        const SizedBox(height: 8),
                        Chip(
                          avatar: const Icon(Icons.pin),
                          label: Text(
                              'Moonlight 配对 PIN: ${session.moonlightPin}'),
                        ),
                      ],
                      const SizedBox(height: 10),
                      Row(
                        children: [
                          const Text('编码格式'),
                          const Spacer(),
                          DropdownButton<String>(
                            value: session.protocol == 'rdp'
                                ? 'h264'
                                : (['hevc', 'h264', 'av1']
                                        .contains(session.codec)
                                    ? session.codec
                                    : 'hevc'),
                            items: const [
                              DropdownMenuItem(
                                  value: 'hevc', child: Text('HEVC (H.265)')),
                              DropdownMenuItem(
                                  value: 'h264', child: Text('H.264 (AVC)')),
                              DropdownMenuItem(value: 'av1', child: Text('AV1')),
                            ],
                            onChanged: (isRunning || session.protocol == 'rdp')
                                ? null
                                : (v) {
                                    if (v != null) {
                                      session.pushStreamParams(newCodec: v);
                                    }
                                  },
                          ),
                        ],
                      ),
                      if (session.protocol == 'rdp')
                        Padding(
                          padding: const EdgeInsets.only(bottom: 4),
                          child: Text(
                            'RDP 协议依据 MS-RDPEGFX 规范使用 H.264 硬件编码；如需 H.265/AV1 请切至 Moonlight。',
                            style: Theme.of(context).textTheme.bodySmall,
                          ),
                        ),
                      Row(
                        children: [
                          const Text('串流分辨率档位'),
                          const Spacer(),
                          DropdownButton<String>(
                            value: pc2aResVal,
                            items: [
                              for (final (v, label) in _streamResItems)
                                DropdownMenuItem(value: v, child: Text(label)),
                            ],
                            onChanged: isMoonlightRunning
                                ? null
                                : (v) {
                                    if (v != null) {
                                      session.pushStreamParams(
                                          newResolutionTier: v);
                                    }
                                  },
                          ),
                        ],
                      ),
                      const SizedBox(height: 8),
                      Text(
                          '码率: ${(session.bitrateKbps / 1000).toStringAsFixed(1)} Mbps'),
                      Slider(
                        min: 1.0,
                        max: 80.0,
                        divisions: 79,
                        value: (session.bitrateKbps / 1000.0).clamp(1.0, 80.0),
                        label:
                            '${(session.bitrateKbps / 1000).toStringAsFixed(0)} Mbps',
                        onChanged: isMoonlightRunning
                            ? null
                            : (v) => session.pushStreamParams(
                                newBitrateKbps: (v * 1000).round()),
                      ),
                      Text('目标帧率: ${session.fps} FPS'),
                      Slider(
                        min: 15,
                        max: 120,
                        divisions: 7,
                        value: session.fps.toDouble().clamp(15, 120),
                        label: '${session.fps} FPS',
                        onChanged: isMoonlightRunning
                            ? null
                            : (v) =>
                                session.pushStreamParams(newFps: v.round()),
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 16),

              // 3. Android Device -> PC Streaming (Independent)
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(
                      color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('安卓设备 → 电脑串流（独立）',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 4),
                      Text(
                        '主镜像窗口最高为安卓设备物理分辨率并取 min；新窗口流转直接使用设定档位（可高于物理屏）。',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      const SizedBox(height: 10),
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(value: 'scrcpy', label: Text('scrcpy')),
                          ButtonSegment(
                              value: 'android_cast', label: Text('选应用/原生')),
                        ],
                        selected: {
                          session.phoneMirrorSource == 'android_cast'
                              ? 'android_cast'
                              : 'scrcpy'
                        },
                        onSelectionChanged: isRunning
                            ? null
                            : (s) => session.pushStreamParams(
                                newPhoneMirrorSource: s.first),
                      ),
                      const SizedBox(height: 10),
                      Row(
                        children: [
                          const Text('投屏分辨率档位'),
                          const Spacer(),
                          DropdownButton<String>(
                            value: a2pcResVal,
                            items: [
                              for (final (v, label) in _streamResItems)
                                DropdownMenuItem(value: v, child: Text(label)),
                            ],
                            onChanged: (v) {
                              if (v != null) {
                                session.pushStreamParams(
                                    newAndroidToPcResolution: v);
                              }
                            },
                          ),
                        ],
                      ),
                      Text('目标帧率: ${session.androidToPcFps} FPS'),
                      Slider(
                        min: 15,
                        max: 120,
                        divisions: 7,
                        value: session.androidToPcFps.toDouble().clamp(15, 120),
                        label: '${session.androidToPcFps} FPS',
                        onChanged: (v) => session.pushStreamParams(
                            newAndroidToPcFps: v.round()),
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 16),

              // 4. Share Mode IME
              Card(
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                  side: BorderSide(
                      color: Theme.of(context).colorScheme.outlineVariant),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('共享模式输入法 (IME)',
                          style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 4),
                      Text(
                        '切换模式时 PC 会通过 ADB 自动记忆并切换安卓设备默认输入法。',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                      const SizedBox(height: 10),
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(
                              value: 'android', label: Text('安卓端 IME (推荐)')),
                          ButtonSegment(
                              value: 'windows', label: Text('Win 端悬浮输入框')),
                        ],
                        selected: {session.imeMode},
                        onSelectionChanged: (s) =>
                            session.pushStreamParams(newImeMode: s.first),
                      ),
                    ],
                  ),
                ),
              ),
            ],
          );
        },
      ),
    );
  }
}

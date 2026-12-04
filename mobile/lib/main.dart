// LAN Transfer Hub - Android app (Flutter).
// Same protocol as the desktop app (lan_hub.py):
//  * UDP broadcast discovery on port 50505
//  * TCP: [4-byte big-endian length][JSON header] -> accept byte -> raw files -> ack byte
import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math';
import 'dart:typed_data';

import 'package:device_info_plus/device_info_plus.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:open_filex/open_filex.dart';
import 'package:path_provider/path_provider.dart';

const discoveryPort = 50505;
const magic = 'LANHUB1';
const chunkSize = 1 << 20;
const peerTimeout = Duration(seconds: 8);

const accents = <String, Color>{
  'Teal': Color(0xFF0EA5A4),
  'Blue': Color(0xFF2563EB),
  'Purple': Color(0xFF7C3AED),
  'Orange': Color(0xFFF97316),
  'Pink': Color(0xFFDB2777),
  'Green': Color(0xFF16A34A),
};

class Pal {
  final bool dark;
  final Color accent;
  const Pal(this.dark, this.accent);
  Color get bg => dark ? const Color(0xFF0B1220) : const Color(0xFFE4E8EF);
  Color get panel => dark ? const Color(0xFF121C30) : const Color(0xFFF2F4F8);
  Color get card => dark ? const Color(0xFF162238) : Colors.white;
  Color get text => dark ? const Color(0xFFE5EDF7) : const Color(0xFF0B1220);
  Color get muted => dark ? const Color(0xFF8A9BB5) : const Color(0xFF4B5563);
  Color get line => dark ? const Color(0xFF22324F) : const Color(0xFFC3CAD6);
  Color get border => dark ? const Color(0xFF2B3E60) : const Color(0xFF1F2937);
  Color get ring => dark ? const Color(0xFF22324F) : const Color(0xFF7C879A);
  Color get ok => dark ? const Color(0xFF34D399) : const Color(0xFF15803D);
  Color get bad => dark ? const Color(0xFFF87171) : const Color(0xFFB91C1C);
}

ThemeData buildTheme(Pal p) {
  final b = p.dark ? Brightness.dark : Brightness.light;
  return ThemeData(
    useMaterial3: true,
    brightness: b,
    scaffoldBackgroundColor: p.bg,
    colorScheme: ColorScheme.fromSeed(seedColor: p.accent, brightness: b)
        .copyWith(primary: p.accent, onPrimary: Colors.white),
    appBarTheme: AppBarTheme(
      backgroundColor: p.panel,
      foregroundColor: p.text,
      elevation: 0,
      scrolledUnderElevation: 0,
      shape: Border(bottom: BorderSide(color: p.border, width: 2)),
    ),
    bottomSheetTheme: BottomSheetThemeData(backgroundColor: p.panel),
  );
}

// ------------------------------------------------------------------ helpers
String human(num n) {
  const units = ['B', 'KB', 'MB', 'GB'];
  var i = 0;
  var v = n.toDouble();
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return i == 0 ? '${v.toStringAsFixed(0)} B' : '${v.toStringAsFixed(1)} ${units[i]}';
}

String randomId() {
  final r = Random.secure();
  return List.generate(16, (_) => r.nextInt(256).toRadixString(16).padLeft(2, '0')).join();
}

Future<String> localIp() async {
  String? fallback;
  try {
    final ifaces = await NetworkInterface.list(type: InternetAddressType.IPv4, includeLoopback: false);
    for (final i in ifaces) {
      final n = i.name.toLowerCase();
      for (final a in i.addresses) {
        if (n.contains('wlan') || n.startsWith('eth') || n.startsWith('ap')) return a.address;
        if (!n.startsWith('rmnet') && !n.startsWith('ccmni') && !n.startsWith('dummy')) {
          fallback ??= a.address;
        }
      }
    }
  } catch (_) {}
  return fallback ?? '0.0.0.0';
}

File uniqueFile(File f) {
  if (!f.existsSync()) return f;
  final p = f.path;
  final dot = p.lastIndexOf('.');
  final slash = p.lastIndexOf('/');
  final hasExt = dot > slash + 1;
  final base = hasExt ? p.substring(0, dot) : p;
  final ext = hasExt ? p.substring(dot) : '';
  var i = 1;
  while (true) {
    final c = File('$base ($i)$ext');
    if (!c.existsSync()) return c;
    i++;
  }
}

/// Buffered reader over a socket stream. Hands out zero-copy views (no extra copies per chunk).
class Reader {
  final StreamIterator<Uint8List> _it;
  Uint8List _buf = Uint8List(0);
  int _off = 0;
  Reader(Stream<Uint8List> s) : _it = StreamIterator<Uint8List>(s);

  Future<void> _fill() async {
    if (!await _it.moveNext()) throw const SocketException('connection closed');
    _buf = _it.current;
    _off = 0;
  }

  Future<Uint8List> readExact(int n) async {
    final out = BytesBuilder(copy: false);
    var need = n;
    while (need > 0) {
      if (_off >= _buf.length) await _fill();
      final take = min(need, _buf.length - _off);
      out.add(Uint8List.sublistView(_buf, _off, _off + take));
      _off += take;
      need -= take;
    }
    return out.takeBytes();
  }

  Future<Uint8List> readUpTo(int max) async {
    if (_off >= _buf.length) await _fill();
    final take = min(max, _buf.length - _off);
    final c = Uint8List.sublistView(_buf, _off, _off + take);
    _off += take;
    return c;
  }

  Future<void> close() async {
    try {
      await _it.cancel();
    } catch (_) {}
  }
}

// ---------------------------------------------------------------- file icons
class FIcon {
  final String asset;
  final bool tint;
  const FIcon(this.asset, this.tint);
}

FIcon fileIcon(String name) {
  final i = name.lastIndexOf('.');
  final ext = i < 0 ? '' : name.substring(i + 1).toLowerCase();
  if (const {'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'heic', 'svg'}.contains(ext)) {
    return const FIcon('photo', true);
  }
  if (const {'mp4', 'mkv', 'mov', 'avi', 'webm', '3gp', 'm4v', 'wmv'}.contains(ext)) {
    return const FIcon('video', false);
  }
  if (const {'mp3', 'wav', 'flac', 'm4a', 'aac', 'ogg', 'opus', 'wma'}.contains(ext)) {
    return const FIcon('audio', false);
  }
  if (const {'zip', 'rar', '7z', 'tar', 'gz', 'tgz', 'bz2'}.contains(ext)) {
    return const FIcon('zip', false);
  }
  return const FIcon('file', true);
}

String deviceAsset(String kind) => kind == 'phone' ? 'phone' : (kind == 'desktop' ? 'desktop' : 'laptop');

Widget icon(String asset, double size, Color? tint) => Image.asset(
      'assets/icons/$asset.png',
      width: size,
      height: size,
      color: tint,
      colorBlendMode: tint == null ? null : BlendMode.srcIn,
      filterQuality: FilterQuality.medium,
    );

// ------------------------------------------------------------------- models
class Peer {
  final String id, name, kind, ip;
  final int port;
  DateTime seen;
  Peer(this.id, this.name, this.kind, this.ip, this.port) : seen = DateTime.now();
}

enum XState { waiting, active, done, failed, declined }

class Xfer {
  static int _n = 0;
  final int id = ++_n;
  final String peerId;
  final bool incoming;
  String name;
  final int size;
  int done = 0;
  double speed = 0;
  XState state = XState.waiting;
  String? path;
  String error = '';
  Xfer(this.peerId, this.incoming, this.name, this.size);
}

String xferStatus(Xfer x) {
  final dir = x.incoming ? 'Received' : 'Sent';
  switch (x.state) {
    case XState.waiting:
      return x.incoming ? 'Starting...' : 'Waiting for the other device to accept...';
    case XState.active:
      return '${x.incoming ? 'Receiving' : 'Sending'} · ${human(x.done)} of ${human(x.size)} · ${human(x.speed)}/s';
    case XState.done:
      return '$dir · ${human(x.size)} · ${human(x.speed)}/s';
    case XState.declined:
      return 'Declined by the other device';
    case XState.failed:
      return x.error.isEmpty ? 'Failed' : 'Failed: ${x.error}';
  }
}

class Ping extends ChangeNotifier {
  void ping() => notifyListeners();
}

// ---------------------------------------------------------------------- hub
class Hub extends ChangeNotifier {
  final String id = randomId();
  String name = 'Android phone';
  String kind = 'phone';
  String ip = '0.0.0.0';
  int port = 0;
  bool dark = false;
  String accentName = 'Teal';
  Color get accent => accents[accentName] ?? accents['Teal']!;
  Pal get pal => Pal(dark, accent);
  final Ping theme = Ping();

  Directory? saveDir;
  File? _settingsFile;
  final Map<String, Peer> peers = {};
  final Map<String, Peer> known = {};
  final List<Xfer> xfers = [];
  String? openPeerId;

  Future<bool> Function(Map<String, dynamic> meta, String ip, String peerId)? onIncoming;
  void Function(Peer peer)? onAccepted;

  ServerSocket? _server;
  RawDatagramSocket? _udp;
  Timer? _announceTimer, _pruneTimer;
  int _lastNotify = 0;

  void _tick({bool force = false}) {
    final now = DateTime.now().millisecondsSinceEpoch;
    if (force || now - _lastNotify > 120) {
      _lastNotify = now;
      notifyListeners();
    }
  }

  // ---- settings
  Future<void> _loadSettings() async {
    final dir = await getApplicationDocumentsDirectory();
    _settingsFile = File('${dir.path}/lan_hub_settings.json');
    try {
      if (await _settingsFile!.exists()) {
        final m = jsonDecode(await _settingsFile!.readAsString()) as Map<String, dynamic>;
        dark = m['dark'] == true;
        if (accents.containsKey(m['accent'])) accentName = m['accent'] as String;
        if (m['name'] is String && (m['name'] as String).isNotEmpty) {
          name = m['name'] as String;
          _nameSaved = true;
        }
      }
    } catch (_) {}
  }

  bool _nameSaved = false;

  Future<void> _saveSettings() async {
    try {
      await _settingsFile?.writeAsString(jsonEncode({'dark': dark, 'accent': accentName, 'name': name}));
    } catch (_) {}
  }

  void setDark(bool v) {
    dark = v;
    _saveSettings();
    theme.ping();
    notifyListeners();
  }

  void setAccent(String n) {
    accentName = n;
    _saveSettings();
    theme.ping();
    notifyListeners();
  }

  void rename(String v) {
    name = v;
    _saveSettings();
    notifyListeners();
  }

  // ---- lifecycle
  Future<void> start() async {
    await _loadSettings();
    if (!_nameSaved) {
      try {
        final info = await DeviceInfoPlugin().androidInfo;
        if (info.model.isNotEmpty) name = info.model;
      } catch (_) {}
    }
    final base = (await getExternalStorageDirectory()) ?? await getApplicationDocumentsDirectory();
    saveDir = Directory('${base.path}/LANHub');
    await saveDir!.create(recursive: true);

    _server = await ServerSocket.bind(InternetAddress.anyIPv4, 0);
    port = _server!.port;
    _server!.listen(_handle);

    try {
      _udp = await RawDatagramSocket.bind(InternetAddress.anyIPv4, discoveryPort, reuseAddress: true);
      _udp!.broadcastEnabled = true;
      _udp!.listen(_onUdp);
    } catch (_) {}

    _announce();
    _announceTimer = Timer.periodic(const Duration(seconds: 2), (_) => _announce());
    _pruneTimer = Timer.periodic(const Duration(seconds: 1), (_) {
      final now = DateTime.now();
      final before = peers.length;
      peers.removeWhere((_, p) => now.difference(p.seen) > peerTimeout);
      if (peers.length != before) notifyListeners();
    });
    notifyListeners();
  }

  Future<void> _announce() async {
    ip = await localIp();
    final udp = _udp;
    if (udp == null) return;
    final msg = utf8.encode(jsonEncode({'magic': magic, 'id': id, 'name': name, 'kind': kind, 'port': port}));
    final targets = <String>{'255.255.255.255'};
    final p = ip.split('.');
    if (p.length == 4 && ip != '0.0.0.0') targets.add('${p[0]}.${p[1]}.${p[2]}.255');
    for (final t in targets) {
      try {
        udp.send(msg, InternetAddress(t), discoveryPort);
      } catch (_) {}
    }
  }

  void _onUdp(RawSocketEvent e) {
    if (e != RawSocketEvent.read) return;
    Datagram? d;
    while ((d = _udp?.receive()) != null) {
      try {
        final m = jsonDecode(utf8.decode(d!.data)) as Map<String, dynamic>;
        if (m['magic'] != magic || m['id'] == id) continue;
        final pid = m['id'] as String;
        final isNew = !peers.containsKey(pid);
        final peer = Peer(pid, '${m['name']}', '${m['kind'] ?? 'laptop'}', d.address.address, m['port'] as int);
        peers[pid] = peer;
        known[pid] = peer;
        if (isNew) notifyListeners();
      } catch (_) {}
    }
  }

  // ---- receiving
  Future<void> _handle(Socket s) async {
    final r = Reader(s);
    final mine = <Xfer>[];
    try {
      s.setOption(SocketOption.tcpNoDelay, true);
      final head = await r.readExact(4).timeout(const Duration(seconds: 30));
      final n = ByteData.sublistView(head).getUint32(0, Endian.big);
      if (n > 2000000) return;
      final meta = jsonDecode(utf8.decode(await r.readExact(n))) as Map<String, dynamic>;
      if (meta['magic'] != magic) return;

      final rip = s.remoteAddress.address;
      var pid = meta['sender_id'] as String?;
      if (pid == null) {
        for (final p in peers.values) {
          if (p.ip == rip) pid = p.id;
        }
      }
      pid ??= rip;

      final ok = onIncoming == null
          ? false
          : await onIncoming!(meta, rip, pid).timeout(const Duration(seconds: 60), onTimeout: () => false);
      s.add([ok ? 1 : 0]);
      await s.flush();
      if (!ok) return;

      final peer = known[pid] ?? Peer(pid, '${meta['sender'] ?? rip}', 'laptop', rip, 0);
      known[pid] = peer;
      final files = (meta['files'] as List).cast<Map<String, dynamic>>();
      for (final f in files) {
        var nm = f['name'].toString().split(RegExp(r'[\\/]')).last;
        if (nm.isEmpty) nm = 'file';
        mine.add(Xfer(pid, true, nm, f['size'] as int));
      }
      xfers.addAll(mine);
      _tick(force: true);
      onAccepted?.call(peer);

      for (final x in mine) {
        final dest = uniqueFile(File('${saveDir!.path}/${x.name}'));
        x.name = dest.uri.pathSegments.last;
        x.path = dest.path;
        x.state = XState.active;
        _tick(force: true);
        final raf = await dest.open(mode: FileMode.write);
        final sw = Stopwatch()..start();
        var last = 0;
        try {
          var left = x.size;
          final bb = BytesBuilder(copy: false);
          while (left > 0) {
            final c = await r.readUpTo(min(left, chunkSize));
            bb.add(c);
            left -= c.length;
            x.done += c.length;
            // write in ~1 MB batches instead of one tiny write per network packet
            if (bb.length >= chunkSize || left == 0) await raf.writeFrom(bb.takeBytes());
            if (sw.elapsedMilliseconds - last > 120) {
              last = sw.elapsedMilliseconds;
              x.speed = x.done / max(sw.elapsedMilliseconds / 1000, 0.001);
              _tick();
            }
          }
        } finally {
          await raf.close();
        }
        x.speed = x.done / max(sw.elapsedMilliseconds / 1000, 0.001);
        x.state = XState.done;
        _tick(force: true);
      }
      s.add([1]);
      await s.flush();
    } catch (e) {
      for (final x in mine) {
        if (x.state == XState.waiting || x.state == XState.active) {
          x.state = XState.failed;
          x.error = '$e';
        }
      }
      _tick(force: true);
    } finally {
      await r.close();
      s.destroy();
    }
  }

  // ---- sending
  Future<void> sendFiles(Peer peer, List<PlatformFile> picked) async {
    final items = <Xfer>[];
    for (final f in picked) {
      if (f.path == null) continue;
      items.add(Xfer(peer.id, false, f.name, await File(f.path!).length())..path = f.path);
    }
    if (items.isEmpty) return;
    xfers.addAll(items);
    _tick(force: true);

    Socket? s;
    Reader? r;
    try {
      s = await Socket.connect(peer.ip, peer.port, timeout: const Duration(seconds: 10));
      s.setOption(SocketOption.tcpNoDelay, true);
      try {
        // bigger send buffer (SO_SNDBUF = 7 on Android/Linux)
        s.setRawOption(RawSocketOption.fromInt(RawSocketOption.levelSocket, 7, 4 << 20));
      } catch (_) {}
      r = Reader(s);
      final header = utf8.encode(jsonEncode({
        'magic': magic,
        'sender': name,
        'sender_id': id,
        'files': [for (final x in items) {'name': x.name, 'size': x.size}],
      }));
      final len = ByteData(4)..setUint32(0, header.length, Endian.big);
      s.add(len.buffer.asUint8List());
      s.add(header);
      await s.flush();

      final ans = await r.readExact(1).timeout(const Duration(seconds: 70));
      if (ans[0] != 1) {
        for (final x in items) {
          x.state = XState.declined;
        }
        _tick(force: true);
        return;
      }

      for (final x in items) {
        x.state = XState.active;
        _tick(force: true);
        final raf = await File(x.path!).open();
        final sw = Stopwatch()..start();
        var last = 0;
        try {
          // read the next block from disk while the previous one is still going out
          var next = raf.read(chunkSize);
          while (true) {
            final c = await next;
            if (c.isEmpty) break;
            next = raf.read(chunkSize);
            s.add(c);
            await s.flush();
            x.done += c.length;
            if (sw.elapsedMilliseconds - last > 120) {
              last = sw.elapsedMilliseconds;
              x.speed = x.done / max(sw.elapsedMilliseconds / 1000, 0.001);
              _tick();
            }
          }
        } finally {
          try {
            await raf.close();
          } catch (_) {}
        }
        x.speed = x.done / max(sw.elapsedMilliseconds / 1000, 0.001);
        x.state = XState.done;
        _tick(force: true);
      }
      await r.readExact(1).timeout(const Duration(seconds: 60));
    } catch (e) {
      for (final x in items) {
        if (x.state != XState.done && x.state != XState.declined) {
          x.state = XState.failed;
          x.error = '$e';
        }
      }
      _tick(force: true);
    } finally {
      await r?.close();
      s?.destroy();
    }
  }

  @override
  void dispose() {
    _announceTimer?.cancel();
    _pruneTimer?.cancel();
    _udp?.close();
    _server?.close();
    super.dispose();
  }
}

// ---------------------------------------------------------------------- app
final navKey = GlobalKey<NavigatorState>();

void main() => runApp(const HubApp());

class HubApp extends StatefulWidget {
  const HubApp({super.key});
  @override
  State<HubApp> createState() => _HubAppState();
}

class _HubAppState extends State<HubApp> {
  final hub = Hub();

  @override
  void initState() {
    super.initState();
    hub.onIncoming = _ask;
    hub.onAccepted = _goto;
    hub.start();
  }

  @override
  void dispose() {
    hub.dispose();
    super.dispose();
  }

  Future<bool> _ask(Map<String, dynamic> meta, String ip, String peerId) async {
    final ctx = navKey.currentState?.overlay?.context;
    if (ctx == null) return false;
    final files = (meta['files'] as List).cast<Map<String, dynamic>>();
    final lines = files.take(6).map((f) => '• ${f['name']} (${human(f['size'] as num)})').join('\n');
    final more = files.length > 6 ? '\n…and ${files.length - 6} more' : '';
    final res = await showDialog<bool>(
      context: ctx,
      barrierDismissible: false,
      builder: (c) => AlertDialog(
        title: Text('${meta['sender'] ?? ip} wants to send'),
        content: Text('$lines$more'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Decline')),
          FilledButton(onPressed: () => Navigator.pop(c, true), child: const Text('Accept')),
        ],
      ),
    );
    return res ?? false;
  }

  void _goto(Peer p) {
    final nav = navKey.currentState;
    if (nav == null || hub.openPeerId == p.id) return;
    final route = MaterialPageRoute<void>(builder: (_) => PeerPage(hub, p.id));
    if (hub.openPeerId != null) {
      nav.pushReplacement(route);
    } else {
      nav.push(route);
    }
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: hub.theme,
      builder: (_, __) => MaterialApp(
        title: 'LAN Transfer Hub',
        debugShowCheckedModeBanner: false,
        navigatorKey: navKey,
        theme: buildTheme(hub.pal),
        home: HomePage(hub),
      ),
    );
  }
}

// --------------------------------------------------------------- home / radar
double radarRadius(Size s) => max(52.0, (min(s.width, s.height) / 2 - 70) * 0.8); // 20% smaller

Offset peerOffset(Peer p, Size s) {
  final h = p.id.hashCode & 0x7fffffff;
  final r = radarRadius(s);
  final ang = (h % 360) * pi / 180;
  final rad = r * (0.5 + 0.45 * ((h >> 9) % 100) / 100);
  return Offset(s.width / 2 + cos(ang) * rad, s.height / 2 - sin(ang) * rad);
}

class RadarPainter extends CustomPainter {
  final Pal pal;
  final double t;
  RadarPainter(this.pal, this.t);

  @override
  void paint(Canvas canvas, Size size) {
    final c = Offset(size.width / 2, size.height / 2);
    final r = radarRadius(size);
    final ring = Paint()
      ..style = PaintingStyle.stroke
      ..color = pal.ring;
    for (var i = 1; i <= 3; i++) {
      canvas.drawCircle(c, r * i / 3, ring);
    }
    final sweep = Paint()
      ..shader = SweepGradient(
        colors: [pal.accent.withAlpha(0), pal.accent.withAlpha(pal.dark ? 95 : 80)],
        stops: const [0.75, 1.0],
        transform: GradientRotation(t * 2 * pi),
      ).createShader(Rect.fromCircle(center: c, radius: r));
    canvas.drawCircle(c, r, sweep);
  }

  @override
  bool shouldRepaint(covariant RadarPainter old) => true;
}

class HomePage extends StatefulWidget {
  final Hub hub;
  const HomePage(this.hub, {super.key});
  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> with SingleTickerProviderStateMixin {
  late final AnimationController ctrl =
      AnimationController(vsync: this, duration: const Duration(seconds: 3))..repeat();
  Hub get hub => widget.hub;

  @override
  void dispose() {
    ctrl.dispose();
    super.dispose();
  }

  void _open(Peer p) {
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => PeerPage(hub, p.id)));
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: hub,
      builder: (context, _) {
        final p = hub.pal;
        return Scaffold(
          appBar: AppBar(
            title: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              const Text('LAN Transfer Hub', style: TextStyle(fontSize: 18, fontWeight: FontWeight.w700)),
              Text('${hub.name} · ${hub.ip}', style: TextStyle(fontSize: 12, color: p.muted)),
            ]),
            actions: [
              IconButton(
                tooltip: 'Settings',
                icon: const Icon(Icons.settings_outlined),
                onPressed: () => showModalBottomSheet<void>(
                  context: context,
                  isScrollControlled: true,
                  builder: (_) => SettingsSheet(hub),
                ),
              ),
            ],
          ),
          body: Column(children: [
            Expanded(
              child: LayoutBuilder(builder: (ctx, box) {
                final size = Size(box.maxWidth, box.maxHeight);
                return Stack(children: [
                  Positioned.fill(
                    child: AnimatedBuilder(
                      animation: ctrl,
                      builder: (_, __) => CustomPaint(painter: RadarPainter(p, ctrl.value)),
                    ),
                  ),
                  // you, in the middle
                  Positioned(
                    left: size.width / 2 - 60,
                    top: size.height / 2 - 34,
                    width: 120,
                    child: Column(mainAxisSize: MainAxisSize.min, children: [
                      Container(
                        width: 68,
                        height: 68,
                        decoration: BoxDecoration(
                          shape: BoxShape.circle,
                          color: p.card,
                          border: Border.all(color: p.accent, width: 3),
                        ),
                        child: Center(child: icon(deviceAsset(hub.kind), 36, p.text)),
                      ),
                      const SizedBox(height: 6),
                      Text('${hub.name} (you)',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(fontSize: 11, color: p.muted)),
                    ]),
                  ),
                  for (final peer in hub.peers.values)
                    Positioned(
                      left: peerOffset(peer, size).dx - 60,
                      top: peerOffset(peer, size).dy - 36,
                      width: 120,
                      child: GestureDetector(
                        behavior: HitTestBehavior.opaque,
                        onTap: () => _open(peer),
                        child: Column(mainAxisSize: MainAxisSize.min, children: [
                          Container(
                            width: 72,
                            height: 72,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              color: p.card,
                              border: Border.all(color: p.dark ? p.accent.withAlpha(170) : p.border, width: 2.4),
                            ),
                            child: Center(child: icon(deviceAsset(peer.kind), 38, p.accent)),
                          ),
                          const SizedBox(height: 6),
                          Text(peer.name,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(fontSize: 13, fontWeight: FontWeight.w600, color: p.text)),
                          Text(peer.ip, style: TextStyle(fontSize: 10, color: p.muted)),
                        ]),
                      ),
                    ),
                ]);
              }),
            ),
            Container(
              width: double.infinity,
              decoration: BoxDecoration(color: p.panel, border: Border(top: BorderSide(color: p.border, width: 2))),
              padding: const EdgeInsets.fromLTRB(16, 12, 16, 12),
              child: SafeArea(
                top: false,
                child: Text(
                  hub.peers.isEmpty
                      ? 'Scanning... open the app on a device on the same Wi-Fi'
                      : 'Tap a device to connect and send files',
                  textAlign: TextAlign.center,
                  style: TextStyle(color: p.muted),
                ),
              ),
            ),
          ]),
        );
      },
    );
  }
}

class SettingsSheet extends StatefulWidget {
  final Hub hub;
  const SettingsSheet(this.hub, {super.key});
  @override
  State<SettingsSheet> createState() => _SettingsSheetState();
}

class _SettingsSheetState extends State<SettingsSheet> {
  late final TextEditingController tc = TextEditingController(text: widget.hub.name);

  @override
  void dispose() {
    tc.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final hub = widget.hub;
    return Padding(
      padding: EdgeInsets.fromLTRB(20, 20, 20, 20 + MediaQuery.of(context).viewInsets.bottom),
      child: ListenableBuilder(
        listenable: hub,
        builder: (context, _) {
          final p = hub.pal;
          return Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text('Settings', style: TextStyle(fontSize: 20, fontWeight: FontWeight.w700, color: p.text)),
            const SizedBox(height: 14),
            Text('Appearance', style: TextStyle(fontSize: 15, fontWeight: FontWeight.w700, color: p.text)),
            SwitchListTile(
              contentPadding: EdgeInsets.zero,
              title: const Text('Dark mode'),
              value: hub.dark,
              onChanged: hub.setDark,
            ),
            const SizedBox(height: 6),
            Text('Accent color', style: TextStyle(color: p.muted)),
            const SizedBox(height: 10),
            Wrap(spacing: 12, children: [
              for (final e in accents.entries)
                GestureDetector(
                  onTap: () => hub.setAccent(e.key),
                  child: Container(
                    width: 38,
                    height: 38,
                    decoration: BoxDecoration(
                      shape: BoxShape.circle,
                      color: e.value,
                      border: Border.all(
                        color: hub.accentName == e.key ? p.text : Colors.transparent,
                        width: 3,
                      ),
                    ),
                  ),
                ),
            ]),
            const SizedBox(height: 18),
            TextField(
              controller: tc,
              decoration: const InputDecoration(labelText: 'Device name', border: OutlineInputBorder()),
              onSubmitted: (v) {
                if (v.trim().isNotEmpty) hub.rename(v.trim());
              },
            ),
            const SizedBox(height: 10),
            Text('Device type: Phone (set automatically)', style: TextStyle(fontSize: 12, color: p.text)),
            const SizedBox(height: 10),
            Text('Received files are saved in:\n${hub.saveDir?.path ?? ''}',
                style: TextStyle(fontSize: 11, color: p.muted)),
          ]);
        },
      ),
    );
  }
}

// -------------------------------------------------------------- transfer page
class PeerPage extends StatefulWidget {
  final Hub hub;
  final String peerId;
  const PeerPage(this.hub, this.peerId, {super.key});
  @override
  State<PeerPage> createState() => _PeerPageState();
}

class _PeerPageState extends State<PeerPage> {
  Hub get hub => widget.hub;

  @override
  void initState() {
    super.initState();
    hub.openPeerId = widget.peerId;
  }

  @override
  void dispose() {
    if (hub.openPeerId == widget.peerId) hub.openPeerId = null;
    super.dispose();
  }

  Future<void> _send() async {
    final peer = hub.peers[widget.peerId];
    if (peer == null) {
      ScaffoldMessenger.of(context).showSnackBar(const SnackBar(content: Text('That device is offline right now')));
      return;
    }
    final files = await FilePicker.pickFiles();
    if (files.isEmpty) return;
    unawaited(hub.sendFiles(peer, files));
  }

  void _showFolder() {
    showDialog<void>(
      context: context,
      builder: (c) => AlertDialog(
        title: const Text('Received files'),
        content: Text('Saved in:\n${hub.saveDir?.path}\n\nTap “Open” on a received file to view it.'),
        actions: [TextButton(onPressed: () => Navigator.pop(c), child: const Text('OK'))],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: hub,
      builder: (context, _) {
        final p = hub.pal;
        final peer = hub.known[widget.peerId];
        final online = hub.peers.containsKey(widget.peerId);
        final items = hub.xfers.where((x) => x.peerId == widget.peerId).toList().reversed.toList();
        return Scaffold(
          appBar: AppBar(
            titleSpacing: 0,
            title: Row(children: [
              icon(deviceAsset(peer?.kind ?? 'laptop'), 34, p.accent),
              const SizedBox(width: 12),
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, mainAxisSize: MainAxisSize.min, children: [
                  Text(peer?.name ?? 'Device',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(fontSize: 17, fontWeight: FontWeight.w700)),
                  Text(online ? '●  Connected · ${peer?.ip ?? ''}' : '●  Offline',
                      style: TextStyle(fontSize: 12, color: online ? p.ok : p.muted)),
                ]),
              ),
            ]),
            actions: [
              IconButton(tooltip: 'Where files are saved', icon: icon('folder', 26, p.text), onPressed: _showFolder),
            ],
          ),
          body: Column(children: [
            Expanded(
              child: items.isEmpty
                  ? Center(
                      child: Padding(
                        padding: const EdgeInsets.all(32),
                        child: Text(
                          'No transfers yet.\nTap “Send files”, or wait for this device to send you something.',
                          textAlign: TextAlign.center,
                          style: TextStyle(color: p.muted),
                        ),
                      ),
                    )
                  : ListView.builder(
                      padding: const EdgeInsets.all(16),
                      itemCount: items.length,
                      itemBuilder: (_, i) => XferTile(items[i], p),
                    ),
            ),
            Container(
              decoration: BoxDecoration(color: p.panel, border: Border(top: BorderSide(color: p.border, width: 2))),
              padding: const EdgeInsets.fromLTRB(16, 12, 16, 12),
              child: SafeArea(
                top: false,
                child: Row(children: [
                  Expanded(
                    child: FilledButton.icon(
                      onPressed: online ? _send : null,
                      icon: icon('open-folder', 22, Colors.white),
                      label: const Padding(
                        padding: EdgeInsets.symmetric(vertical: 12),
                        child: Text('Send files', style: TextStyle(fontWeight: FontWeight.w700)),
                      ),
                    ),
                  ),
                ]),
              ),
            ),
          ]),
        );
      },
    );
  }
}

class XferTile extends StatelessWidget {
  final Xfer x;
  final Pal p;
  const XferTile(this.x, this.p, {super.key});

  @override
  Widget build(BuildContext context) {
    final ic = fileIcon(x.name);
    final inProgress = x.state == XState.waiting || x.state == XState.active;
    final statusColor = x.state == XState.done
        ? p.ok
        : (x.state == XState.failed || x.state == XState.declined ? p.bad : p.muted);
    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: p.card,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: p.border, width: 1.6),
      ),
      child: Row(children: [
        icon(ic.asset, 40, ic.tint ? p.accent : null),
        const SizedBox(width: 14),
        Expanded(
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text(x.name,
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(fontWeight: FontWeight.w700, color: p.text)),
            const SizedBox(height: 3),
            Text(xferStatus(x), style: TextStyle(fontSize: 12, color: statusColor)),
            if (inProgress) ...[
              const SizedBox(height: 8),
              ClipRRect(
                borderRadius: BorderRadius.circular(4),
                child: LinearProgressIndicator(
                  value: x.state == XState.waiting ? null : (x.size == 0 ? 1.0 : x.done / x.size),
                  minHeight: 6,
                  color: p.accent,
                  backgroundColor: p.line,
                ),
              ),
            ],
          ]),
        ),
        if (x.incoming && x.state == XState.done && x.path != null)
          TextButton(onPressed: () => OpenFilex.open(x.path!), child: const Text('Open')),
      ]),
    );
  }
}

// LAN Transfer Hub - Android app (Flutter, no Expo).
// Speaks the same protocol as the Python desktop app (lan_hub.py):
//  * UDP broadcast discovery on port 50505
//  * TCP transfer: [4-byte big-endian length][JSON header] -> accept byte -> raw files -> ack byte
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

const bg = Color(0xFF0B1220);
const ringColor = Color(0xFF1D2B44);
const accent = Color(0xFF2DD4BF);
const textColor = Color(0xFFE5EDF7);
const muted = Color(0xFF7B8AA3);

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

/// Buffered reader on top of a socket stream.
class Reader {
  final StreamIterator<List<int>> _it;
  List<int> _buf = const [];
  int _off = 0;
  Reader(Stream<List<int>> s) : _it = StreamIterator<List<int>>(s);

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
      out.add(_buf.sublist(_off, _off + take));
      _off += take;
      need -= take;
    }
    return out.toBytes();
  }

  Future<List<int>> readUpTo(int max) async {
    if (_off >= _buf.length) await _fill();
    final take = min(max, _buf.length - _off);
    final c = _buf.sublist(_off, _off + take);
    _off += take;
    return c;
  }

  Future<void> close() async {
    try {
      await _it.cancel();
    } catch (_) {}
  }
}

class Peer {
  final String id, name, kind, ip;
  final int port;
  DateTime seen;
  Peer(this.id, this.name, this.kind, this.ip, this.port) : seen = DateTime.now();
}

class Hub extends ChangeNotifier {
  final String id = randomId();
  String name = 'Android phone';
  String kind = 'phone';
  String ip = '0.0.0.0';
  int port = 0;
  Directory? saveDir;
  final Map<String, Peer> peers = {};
  final List<File> received = [];
  double progress = 0;
  String status = 'Scanning...';
  bool busy = false;

  Future<bool> Function(Map<String, dynamic> meta, String ip)? onIncoming;

  ServerSocket? _server;
  RawDatagramSocket? _udp;
  Timer? _announceTimer, _pruneTimer;

  Future<void> start() async {
    try {
      final info = await DeviceInfoPlugin().androidInfo;
      if (info.model.isNotEmpty) name = info.model;
    } catch (_) {}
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
    } catch (e) {
      _set(0, 'Discovery failed: $e');
    }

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
        peers[pid] = Peer(pid, '${m['name']}', '${m['kind'] ?? 'laptop'}', d.address.address, m['port'] as int);
        if (isNew) notifyListeners();
      } catch (_) {}
    }
  }

  void rename(String v) {
    name = v;
    notifyListeners();
  }

  void _set(double p, String s) {
    progress = p;
    status = s;
    notifyListeners();
  }

  // ---------------------------------------------------------------- receive
  Future<void> _handle(Socket s) async {
    final r = Reader(s);
    try {
      final head = await r.readExact(4).timeout(const Duration(seconds: 30));
      final n = ByteData.sublistView(head).getUint32(0, Endian.big);
      if (n > 2000000) return;
      final meta = jsonDecode(utf8.decode(await r.readExact(n))) as Map<String, dynamic>;
      if (meta['magic'] != magic) return;

      final ok = onIncoming == null
          ? false
          : await onIncoming!(meta, s.remoteAddress.address)
              .timeout(const Duration(seconds: 60), onTimeout: () => false);
      s.add([ok ? 1 : 0]);
      await s.flush();
      if (!ok) return;

      final files = (meta['files'] as List).cast<Map<String, dynamic>>();
      var total = files.fold<int>(0, (a, f) => a + (f['size'] as int));
      if (total == 0) total = 1;
      var done = 0;
      final sw = Stopwatch()..start();
      var last = 0;
      for (final f in files) {
        var name = f['name'].toString().split(RegExp(r'[\\/]')).last;
        if (name.isEmpty) name = 'file';
        final dest = uniqueFile(File('${saveDir!.path}/$name'));
        final raf = await dest.open(mode: FileMode.write);
        try {
          var left = f['size'] as int;
          while (left > 0) {
            final c = await r.readUpTo(min(left, chunkSize));
            await raf.writeFrom(c);
            left -= c.length;
            done += c.length;
            if (sw.elapsedMilliseconds - last > 100) {
              last = sw.elapsedMilliseconds;
              final speed = done / max(sw.elapsedMilliseconds / 1000, 0.001);
              _set(done / total, 'Receiving ${dest.uri.pathSegments.last} - ${human(speed)}/s');
            }
          }
        } finally {
          await raf.close();
        }
        received.insert(0, dest);
      }
      s.add([1]);
      await s.flush();
      _set(1, 'Received ${files.length} file(s)');
    } catch (e) {
      _set(0, 'Receive failed: $e');
    } finally {
      await r.close();
      s.destroy();
    }
  }

  // ------------------------------------------------------------------- send
  Future<bool> sendFiles(Peer peer, List<PlatformFile> picked) async {
    if (busy) return false;
    busy = true;
    Socket? s;
    Reader? r;
    try {
      final items = <Map<String, Object>>[];
      for (final f in picked) {
        if (f.path == null) continue;
        items.add({'path': f.path!, 'name': f.name, 'size': await File(f.path!).length()});
      }
      if (items.isEmpty) return false;

      _set(0, 'Waiting for ${peer.name} to accept...');
      s = await Socket.connect(peer.ip, peer.port, timeout: const Duration(seconds: 10));
      r = Reader(s);
      final header = utf8.encode(jsonEncode({
        'magic': magic,
        'sender': name,
        'files': [for (final i in items) {'name': i['name'], 'size': i['size']}],
      }));
      final len = ByteData(4)..setUint32(0, header.length, Endian.big);
      s.add(len.buffer.asUint8List());
      s.add(header);
      await s.flush();

      final ans = await r.readExact(1).timeout(const Duration(seconds: 70));
      if (ans[0] != 1) {
        _set(0, '${peer.name} declined');
        return false;
      }

      var total = items.fold<int>(0, (a, i) => a + (i['size'] as int));
      if (total == 0) total = 1;
      var done = 0;
      final sw = Stopwatch()..start();
      var last = 0;
      for (final i in items) {
        await s.addStream(File(i['path'] as String).openRead().map((c) {
          done += c.length;
          if (sw.elapsedMilliseconds - last > 100) {
            last = sw.elapsedMilliseconds;
            final speed = done / max(sw.elapsedMilliseconds / 1000, 0.001);
            _set(done / total, 'Sending ${i['name']} - ${human(speed)}/s');
          }
          return c;
        }));
      }
      await s.flush();
      await r.readExact(1).timeout(const Duration(seconds: 60));
      _set(1, 'Sent ${items.length} file(s) to ${peer.name}');
      return true;
    } catch (e) {
      _set(0, 'Send failed: $e');
      return false;
    } finally {
      busy = false;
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

// ------------------------------------------------------------------- icons
void drawIcon(Canvas c, String kind, Offset o, double s, Color col) {
  final stroke = Paint()
    ..style = PaintingStyle.stroke
    ..strokeWidth = max(2, s / 12)
    ..strokeJoin = StrokeJoin.round
    ..strokeCap = StrokeCap.round
    ..color = col;
  final fill = Paint()..color = bg;
  final solid = Paint()..color = col;
  RRect rr(double l, double t, double r, double b, double rad) => RRect.fromLTRBR(
      o.dx + l * s, o.dy + t * s, o.dx + r * s, o.dy + b * s, Radius.circular(rad * s));
  Offset pt(double x, double y) => Offset(o.dx + x * s, o.dy + y * s);

  switch (kind) {
    case 'phone':
      final body = rr(-.42, -.8, .42, .8, .14);
      c.drawRRect(body, fill);
      c.drawRRect(body, stroke);
      c.drawRRect(rr(-.12, -.8, .12, -.66, .07), solid);
      c.drawLine(pt(-.2, .66), pt(.2, .66), stroke);
      break;
    case 'desktop':
      final body = rr(-.8, -.65, .8, .3, .08);
      c.drawRRect(body, fill);
      c.drawRRect(body, stroke);
      c.drawLine(pt(0, .3), pt(0, .6), stroke);
      c.drawLine(pt(-.35, .62), pt(.35, .62), stroke);
      break;
    default:
      final screen = rr(-.65, -.6, .65, .25, .07);
      c.drawRRect(screen, fill);
      c.drawRRect(screen, stroke);
      final base = rr(-.9, .33, .9, .48, .06);
      c.drawRRect(base, solid);
      c.drawCircle(pt(0, -.52), 2, solid);
  }
}

void drawText(Canvas c, String t, Offset center, double size, Color col, {bool bold = false}) {
  final tp = TextPainter(
    text: TextSpan(
        text: t,
        style: TextStyle(color: col, fontSize: size, fontWeight: bold ? FontWeight.w600 : FontWeight.w400)),
    textDirection: TextDirection.ltr,
    maxLines: 1,
    ellipsis: '…',
  )..layout(maxWidth: 150);
  tp.paint(c, center - Offset(tp.width / 2, tp.height / 2));
}

double radarRadius(Size s) => max(60, min(s.width, s.height) / 2 - 64);

Offset peerOffset(Peer p, Size s) {
  final h = p.id.hashCode & 0x7fffffff;
  final r = radarRadius(s);
  final ang = (h % 360) * pi / 180;
  final rad = r * (0.5 + 0.45 * ((h >> 9) % 100) / 100);
  return Offset(s.width / 2 + cos(ang) * rad, s.height / 2 - sin(ang) * rad);
}

class RadarPainter extends CustomPainter {
  final Hub hub;
  final double t;
  RadarPainter(this.hub, this.t);

  @override
  void paint(Canvas canvas, Size size) {
    final c = Offset(size.width / 2, size.height / 2);
    final r = radarRadius(size);

    final ring = Paint()
      ..style = PaintingStyle.stroke
      ..color = ringColor;
    for (var i = 1; i <= 3; i++) {
      canvas.drawCircle(c, r * i / 3, ring);
    }

    final sweep = Paint()
      ..shader = SweepGradient(
        colors: [accent.withAlpha(0), accent.withAlpha(95)],
        stops: const [0.75, 1.0],
        transform: GradientRotation(t * 2 * pi),
      ).createShader(Rect.fromCircle(center: c, radius: r));
    canvas.drawCircle(c, r, sweep);

    for (final p in hub.peers.values) {
      final o = peerOffset(p, size);
      canvas.drawCircle(
          o,
          40,
          Paint()
            ..style = PaintingStyle.stroke
            ..color = accent.withAlpha(90));
      drawIcon(canvas, p.kind, o.translate(0, -2), 34, accent);
      drawText(canvas, p.name, o.translate(0, 56), 13, textColor, bold: true);
      drawText(canvas, p.ip, o.translate(0, 72), 10, muted);
    }

    canvas.drawCircle(c, 34, Paint()..color = bg);
    canvas.drawCircle(
        c,
        34,
        Paint()
          ..style = PaintingStyle.stroke
          ..strokeWidth = 2
          ..color = accent);
    drawIcon(canvas, hub.kind, c, 30, textColor);
    drawText(canvas, '${hub.name} (you)', c.translate(0, 52), 12, muted);

    if (hub.peers.isEmpty) {
      drawText(canvas, 'Scanning... open the app on a device on the same Wi-Fi',
          Offset(size.width / 2, size.height - 24), 12, muted);
    }
  }

  @override
  bool shouldRepaint(covariant RadarPainter old) => true;
}

// ---------------------------------------------------------------------- UI
void main() => runApp(const HubApp());

class HubApp extends StatelessWidget {
  const HubApp({super.key});
  @override
  Widget build(BuildContext context) => MaterialApp(
        title: 'LAN Transfer Hub',
        debugShowCheckedModeBanner: false,
        theme: ThemeData.dark(useMaterial3: true).copyWith(
          scaffoldBackgroundColor: bg,
          colorScheme: const ColorScheme.dark(primary: accent, surface: bg),
          appBarTheme: const AppBarTheme(backgroundColor: bg, elevation: 0),
        ),
        home: const Home(),
      );
}

class Home extends StatefulWidget {
  const Home({super.key});
  @override
  State<Home> createState() => _HomeState();
}

class _HomeState extends State<Home> with SingleTickerProviderStateMixin {
  final hub = Hub();
  late final AnimationController ctrl =
      AnimationController(vsync: this, duration: const Duration(seconds: 3))..repeat();
  List<PlatformFile> staged = [];

  @override
  void initState() {
    super.initState();
    hub.onIncoming = _ask;
    hub.start();
  }

  @override
  void dispose() {
    ctrl.dispose();
    hub.dispose();
    super.dispose();
  }

  Future<bool> _ask(Map<String, dynamic> meta, String ip) async {
    if (!mounted) return false;
    final files = (meta['files'] as List).cast<Map<String, dynamic>>();
    final lines = files.take(6).map((f) => '• ${f['name']} (${human(f['size'] as num)})').join('\n');
    final more = files.length > 6 ? '\n…and ${files.length - 6} more' : '';
    final res = await showDialog<bool>(
      context: context,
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

  Future<void> _pick() async {
      final files = await FilePicker.pickFiles();
      if (files.isNotEmpty) setState(() => staged = [...staged, ...files]);
  }

  Future<void> _send(Peer p) async {
    var files = staged;
    if (files.isEmpty) {
      files = await FilePicker.pickFiles();
      if (files.isEmpty) return;
    }
    final ok = await hub.sendFiles(p, files);
    if (ok) {
      if (mounted) setState(() => staged = []);
    }
  }

  Future<void> _rename() async {
    final tc = TextEditingController(text: hub.name);
    final v = await showDialog<String>(
      context: context,
      builder: (c) => AlertDialog(
        title: const Text('Device name'),
        content: TextField(controller: tc, autofocus: true),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(c, tc.text.trim()), child: const Text('Save')),
        ],
      ),
    );
    if (v != null && v.isNotEmpty) {
      hub.rename(v);
    }
  }

  void _showReceived() {
    showModalBottomSheet(
      context: context,
      backgroundColor: const Color(0xFF121C30),
      builder: (c) => SafeArea(
        child: ListenableBuilder(
          listenable: hub,
          builder: (_, __) => ListView(
            shrinkWrap: true,
            padding: const EdgeInsets.all(16),
            children: [
              const Text('Received files', style: TextStyle(fontSize: 18, fontWeight: FontWeight.w600)),
              const SizedBox(height: 4),
              Text('${hub.saveDir?.path}', style: const TextStyle(color: muted, fontSize: 11)),
              const SizedBox(height: 8),
              if (hub.received.isEmpty) const Text('Nothing yet.', style: TextStyle(color: muted)),
              for (final f in hub.received)
                ListTile(
                  dense: true,
                  leading: const Icon(Icons.insert_drive_file_outlined, color: accent),
                  title: Text(f.uri.pathSegments.last, maxLines: 1, overflow: TextOverflow.ellipsis),
                  subtitle: Text(human(f.lengthSync())),
                  onTap: () => OpenFilex.open(f.path),
                ),
            ],
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: ListenableBuilder(
          listenable: hub,
          builder: (_, __) => Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            const Text('LAN Transfer Hub', style: TextStyle(fontSize: 18, fontWeight: FontWeight.w700)),
            Text('${hub.name} · ${hub.ip}', style: const TextStyle(fontSize: 12, color: muted)),
          ]),
        ),
        actions: [IconButton(onPressed: _rename, icon: const Icon(Icons.edit_outlined))],
      ),
      body: Column(children: [
        Expanded(
          child: LayoutBuilder(builder: (ctx, box) {
            final size = Size(box.maxWidth, box.maxHeight);
            return GestureDetector(
              behavior: HitTestBehavior.opaque,
              onTapUp: (d) {
                for (final p in hub.peers.values.toList()) {
                  if ((peerOffset(p, size) - d.localPosition).distance < 52) {
                    _send(p);
                    return;
                  }
                }
              },
              child: AnimatedBuilder(
                animation: Listenable.merge([ctrl, hub]),
                builder: (_, __) => CustomPaint(size: size, painter: RadarPainter(hub, ctrl.value)),
              ),
            );
          }),
        ),
        ListenableBuilder(
          listenable: hub,
          builder: (_, __) => Container(
            padding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
            decoration: const BoxDecoration(color: Color(0xFF121C30)),
            child: SafeArea(
              top: false,
              child: Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(hub.status, style: const TextStyle(color: muted), maxLines: 1, overflow: TextOverflow.ellipsis),
                const SizedBox(height: 6),
                LinearProgressIndicator(value: hub.progress, color: accent, backgroundColor: ringColor),
                const SizedBox(height: 12),
                Row(children: [
                  Expanded(
                    child: FilledButton.icon(
                      onPressed: _pick,
                      icon: const Icon(Icons.add),
                      label: Text(staged.isEmpty ? 'Add files' : '${staged.length} ready'),
                    ),
                  ),
                  if (staged.isNotEmpty) ...[
                    const SizedBox(width: 8),
                    IconButton(onPressed: () => setState(() => staged = []), icon: const Icon(Icons.close)),
                  ],
                  const SizedBox(width: 8),
                  Expanded(
                    child: OutlinedButton.icon(
                      onPressed: _showReceived,
                      icon: const Icon(Icons.inbox_outlined),
                      label: Text('Received (${hub.received.length})'),
                    ),
                  ),
                ]),
              ]),
            ),
          ),
        ),
      ]),
    );
  }
}

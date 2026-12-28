// Written into a checkout's test/ folder by the factory's visual check (orchestrator/ui_check/
// flutter_preview.py), never committed to the repository. `flutter test` loads this file for every
// test in the folder, so the project's own widget tests double as screenshot scenes: after each
// `testWidgets` body, while the screen is still mounted, the final frame is saved as a PNG and a
// record of how it went is added to manifest.json (the same shape the web capture writes).
//
// Configured by environment variables (the host sets them):
//   AI_FACTORY_PREVIEW_OUT       folder for the PNGs and manifest.json (required)
//   AI_FACTORY_VIEWPORT          logical screen size, "375x812" (default)
//   AI_FACTORY_PIXEL_RATIO       device pixel ratio, "2" (default)
//
// Text in `flutter test` is drawn with a placeholder block font unless fonts are loaded, which would
// make every screenshot unreadable, so the app's own fonts (pubspec.yaml) and the SDK's Roboto and
// Material icon fonts are loaded first. Nothing here changes what a test asserts.

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';

final String _out = Platform.environment['AI_FACTORY_PREVIEW_OUT'] ?? '';
final List<Map<String, Object?>> _pages = <Map<String, Object?>>[];

(double, double) _viewport() {
  final raw = Platform.environment['AI_FACTORY_VIEWPORT'] ?? '375x812';
  final parts = raw.split('x');
  final w = double.tryParse(parts.first) ?? 375;
  final h = double.tryParse(parts.length > 1 ? parts[1] : '') ?? 812;
  return (w, h);
}

double _pixelRatio() => double.tryParse(Platform.environment['AI_FACTORY_PIXEL_RATIO'] ?? '') ?? 2;

Future<void> _loadFont(String family, Future<ByteData> bytes) async {
  final loader = FontLoader(family)..addFont(bytes);
  await loader.load();
}

Future<void> _loadFonts() async {
  // The SDK ships Roboto (the Material default) and the icon font next to its artifacts.
  final root = Platform.environment['FLUTTER_ROOT'] ?? '';
  final materialFonts = '$root/bin/cache/artifacts/material_fonts';
  for (final entry in <String, String>{
    'Roboto': 'Roboto-Regular.ttf',
    'MaterialIcons': 'MaterialIcons-Regular.otf',
  }.entries) {
    final file = File('$materialFonts/${entry.value}');
    if (file.existsSync()) {
      final data = file.readAsBytesSync();
      await _loadFont(entry.key, Future.value(ByteData.sublistView(data)));
    }
  }
  // The app's own fonts and those of its packages, as pubspec.yaml declares them.
  try {
    final manifest = json.decode(await rootBundle.loadString('FontManifest.json')) as List<dynamic>;
    for (final family in manifest.cast<Map<String, dynamic>>()) {
      final name = family['family'] as String;
      final loader = FontLoader(name);
      for (final font in (family['fonts'] as List<dynamic>).cast<Map<String, dynamic>>()) {
        loader.addFont(rootBundle.load(font['asset'] as String));
      }
      await loader.load();
    }
  } catch (_) {
    // No font manifest (no fonts declared): the SDK fonts above are all there is.
  }
}

String _slug(String text) {
  final s = text.toLowerCase().replaceAll(RegExp(r'[^a-z0-9]+'), '-');
  final trimmed = s.replaceAll(RegExp(r'^-+|-+$'), '');
  return trimmed.length > 60 ? trimmed.substring(0, 60) : trimmed;
}

void _writeManifest() {
  File('$_out/manifest.json').writeAsStringSync(json.encode(<String, Object?>{'pages': _pages}));
}

class _PreviewBinding extends AutomatedTestWidgetsFlutterBinding {
  _PreviewBinding() : super();

  @override
  Future<void> runTest(
    Future<void> Function() testBody,
    VoidCallback invariantTester, {
    String description = '',
  }) {
    final (w, h) = _viewport();
    final ratio = _pixelRatio();
    final view = platformDispatcher.implicitView;
    if (view != null) {
      view.physicalSize = ui.Size(w * ratio, h * ratio);
      view.devicePixelRatio = ratio;
    }
    return super.runTest(() async {
      final errors = <String>[];
      final previous = FlutterError.onError;
      FlutterError.onError = (FlutterErrorDetails details) {
        errors.add(details.exceptionAsString().split('\n').first);
        previous?.call(details);
      };
      var failed = false;
      try {
        await testBody();
      } catch (_) {
        failed = true;
        rethrow;
      } finally {
        await _capture(description, errors, failed, w, h);
        FlutterError.onError = previous;
      }
    }, invariantTester, description: description);
  }

  Future<void> _capture(
    String description,
    List<String> errors,
    bool failed,
    double w,
    double h,
  ) async {
    final id = 't${_pages.length}';
    String? shot;
    try {
      final root = rootElement;
      if (_out.isNotEmpty && root != null && root.renderObject != null) {
        await runAsync(() async {
          var render = root.renderObject!;
          while (!render.isRepaintBoundary) {
            render = render.parent!;
          }
          final layer = render.debugLayer! as OffsetLayer;
          final image = await layer.toImage(render.paintBounds);
          final bytes = await image.toByteData(format: ui.ImageByteFormat.png);
          if (bytes != null) {
            shot = '$id-${_slug(description)}.png';
            File('$_out/$shot').writeAsBytesSync(bytes.buffer.asUint8List());
          }
        });
      }
    } catch (e) {
      errors.add('screenshot failed: $e');
    }
    final overflowed = errors.any((e) => e.contains('overflowed'));
    _pages.add(<String, Object?>{
      'id': id,
      'route': description,
      'viewport': <double>[w, h],
      'status': failed && shot == null ? 500 : 200,
      'test_failed': failed,
      'console_errors': errors.take(10).toList(),
      'overflow': overflowed,
      'screenshot': shot,
      'elements': <Object?>[],
    });
    if (_out.isNotEmpty) {
      _writeManifest();
    }
  }
}

Future<void> testExecutable(FutureOr<void> Function() testMain) async {
  if (_out.isEmpty) {
    await testMain();
    return;
  }
  Directory(_out).createSync(recursive: true);
  _PreviewBinding();
  await _loadFonts();
  await testMain();
}

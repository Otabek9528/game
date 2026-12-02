import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' show ImageFilter;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:intl/intl.dart';

import '../../app_services.dart';
import '../../core/account.dart';
import '../../core/app_language.dart';
import '../../core/push_reports.dart';
import '../../core/theme.dart';
import '../../core/widgets/fit.dart';
import '../../l10n/app_localizations.dart';
import '../home/feature_catalog.dart';
import '../home/sections.dart';
import '../qna/qna_parts.dart';
import 'rich_message.dart';

void openInboxMessage(BuildContext context, AppServices services, InboxItem item) {
  HapticFeedback.selectionClick();
  // A campaign message tells the admin it was read (nothing about who).
  unawaited(pushReports.send(item.data, PushEvent.read));
  Navigator.of(context).push(
    MaterialPageRoute<void>(builder: (_) => InboxMessageScreen(services: services, item: item)),
  );
}

/// One message from the inbox, whole: its photos, all of its text (links,
/// Telegram names and phone numbers can be tapped, any of it copied), and
/// the page it is about.
class InboxMessageScreen extends StatelessWidget {
  const InboxMessageScreen({super.key, required this.services, required this.item});

  final AppServices services;
  final InboxItem item;

  void _openLink(Uri uri) {
    unawaited(pushReports.send(item.data, PushEvent.clicked, link: uri.toString()));
    unawaited(services.openLink(uri));
  }

  @override
  Widget build(BuildContext context) {
    final s = AppLocalizations.of(context);
    final p = VegukinPalette.of(context);
    final language = services.locale.language ?? AppLanguage.uz;
    final target = featureForPush(item.data);
    final when = DateFormat(language == AppLanguage.uz ? 'd-MMMM, HH:mm' : 'd MMMM, HH:mm', language.code).format(item.at);
    return Scaffold(
      backgroundColor: p.page,
      appBar: AppBar(
        title: FitLine(s.inboxMessage),
        backgroundColor: p.page,
        surfaceTintColor: Colors.transparent,
      ),
      body: ListView(
        padding: EdgeInsets.fromLTRB(16, 4, 16, 28 + MediaQuery.paddingOf(context).bottom),
        children: [
          Row(
            children: [
              Container(
                width: 34,
                height: 34,
                alignment: Alignment.center,
                decoration: BoxDecoration(color: p.badge, shape: BoxShape.circle),
                child: Text(target?.emoji ?? '🔔', style: const TextStyle(fontSize: 16)),
              ),
              const SizedBox(width: 10),
              Expanded(
                child: Text(
                  [if (target != null) target.label(s), when].join('  ·  '),
                  style: TextStyle(fontSize: 13, fontWeight: FontWeight.w600, color: p.inkMuted),
                ),
              ),
            ],
          ),
          const SizedBox(height: 14),
          SelectableText(
            item.title,
            style: TextStyle(
              fontFamily: Brand.displayFont,
              fontSize: 24,
              fontWeight: FontWeight.w700,
              height: 1.25,
              color: p.ink,
            ),
          ),
          if (item.images.isNotEmpty) ...[
            const SizedBox(height: 16),
            InboxPhotos(urls: item.images),
          ],
          if (item.html case final html?) ...[
            const SizedBox(height: 16),
            RichMessage(
              html,
              style: TextStyle(fontSize: 16, height: 1.55, color: p.ink),
              onLink: (uri) => _openLink(uri),
            ),
          ] else if (item.text.isNotEmpty) ...[
            const SizedBox(height: 16),
            LinkedText(
              item.text,
              phones: true,
              style: TextStyle(fontSize: 16, height: 1.55, color: p.ink),
              onLink: (uri) => _openLink(uri),
            ),
          ],
          if (target != null) ...[
            const SizedBox(height: 26),
            FilledButton.icon(
              onPressed: () {
                openSection(context, target, services);
              },
              icon: Text(target.emoji, style: const TextStyle(fontSize: 18)),
              label: Text(s.inboxOpenSection(target.label(s))),
            ),
          ],
        ],
      ),
    );
  }
}

/// A message's photos in one steady frame: the first photo's shape, but
/// never taller than 4:5, wider than 2:1 or more than about half the screen,
/// so a tall poster doesn't take the page and nothing moves while swiping.
/// Each photo is shown whole; where its shape differs from the frame, the
/// space around it is the photo itself, blurred, never an empty band. A tap
/// shows them full screen, to zoom.
class InboxPhotos extends StatefulWidget {
  const InboxPhotos({super.key, required this.urls});

  final List<String> urls;

  /// The frame's shape (width ÷ height) for a first photo of [ratio].
  static double frameShape(double? ratio) => (ratio ?? 4 / 5).clamp(4 / 5, 2.0);

  /// At most this share of the screen's height.
  static const maxScreenShare = 0.55;

  @override
  State<InboxPhotos> createState() => _InboxPhotosState();
}

class _InboxPhotosState extends State<InboxPhotos> {
  final _pages = PageController();
  (ImageStream, ImageStreamListener)? _first;

  /// The first photo's width ÷ height, once it has loaded.
  double? _ratio;
  int _page = 0;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (_first != null) return;
    // The same image the page shows (one download): only its size.
    final stream = NetworkImage(widget.urls.first).resolve(createLocalImageConfiguration(context));
    final listener = ImageStreamListener(
      (info, _) {
        final ratio = info.image.width / info.image.height;
        info.dispose();
        if (mounted && ratio != _ratio) setState(() => _ratio = ratio);
      },
      onError: (_, _) {}, // The frame keeps 4:5 and shows the broken picture.
    );
    stream.addListener(listener);
    _first = (stream, listener);
    // The rest start now, so a swipe finds them ready.
    for (final url in widget.urls.skip(1)) {
      unawaited(precacheImage(NetworkImage(url), context, onError: (_, _) {}));
    }
  }

  @override
  void dispose() {
    if (_first case (final stream, final listener)) stream.removeListener(listener);
    _pages.dispose();
    super.dispose();
  }

  void _open(int index) {
    Navigator.of(context).push(
      MaterialPageRoute<void>(fullscreenDialog: true, builder: (_) => _PhotoViewer(urls: widget.urls, first: index)),
    );
  }

  @override
  Widget build(BuildContext context) {
    final s = AppLocalizations.of(context);
    final p = VegukinPalette.of(context);
    final urls = widget.urls;
    final screen = MediaQuery.sizeOf(context).height;
    Widget photo(int i) => Semantics(
          button: true,
          image: true,
          label: s.inboxPhoto(i + 1, urls.length),
          child: GestureDetector(onTap: () => _open(i), child: _FramedPhoto(url: urls[i])),
        );

    final frame = ClipRRect(
      borderRadius: BorderRadius.circular(16),
      child: LayoutBuilder(
        builder: (context, constraints) => AnimatedContainer(
          key: const ValueKey('inbox-photos-frame'),
          duration: const Duration(milliseconds: 200),
          curve: Curves.easeOut,
          height: math.min(
            constraints.maxWidth / InboxPhotos.frameShape(_ratio),
            screen * InboxPhotos.maxScreenShare,
          ),
          color: p.badge,
          child: urls.length == 1
              ? photo(0)
              : Stack(
                  fit: StackFit.expand,
                  children: [
                    PageView.builder(
                      controller: _pages,
                      itemCount: urls.length,
                      onPageChanged: (i) => setState(() => _page = i),
                      itemBuilder: (context, i) => photo(i),
                    ),
                    Positioned(
                      top: 10,
                      right: 10,
                      child: _Count(text: '${_page + 1} / ${urls.length}'),
                    ),
                  ],
                ),
        ),
      ),
    );
    if (urls.length == 1) return frame;
    return Column(
      children: [
        frame,
        const SizedBox(height: 10),
        Row(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            for (var i = 0; i < urls.length; i++)
              AnimatedContainer(
                duration: const Duration(milliseconds: 200),
                margin: const EdgeInsets.symmetric(horizontal: 3),
                width: i == _page ? 18 : 6,
                height: 6,
                decoration: BoxDecoration(
                  color: i == _page ? p.accent : p.hairlineStrong,
                  borderRadius: BorderRadius.circular(3),
                ),
              ),
          ],
        ),
      ],
    );
  }
}

/// One photo, whole, filling its frame: behind it the same photo blurred and
/// dimmed, which shows only where the shapes differ.
class _FramedPhoto extends StatelessWidget {
  const _FramedPhoto({required this.url});

  final String url;

  @override
  Widget build(BuildContext context) {
    return Stack(
      fit: StackFit.expand,
      children: [
        ClipRect(
          child: ImageFiltered(
            imageFilter: ImageFilter.blur(sigmaX: 22, sigmaY: 22),
            // Larger than the frame: the blur's faded rim falls outside it.
            child: Transform.scale(
              scale: 1.3,
              child: Image.network(
                url,
                fit: BoxFit.cover,
                excludeFromSemantics: true,
                errorBuilder: (context, error, stack) => const SizedBox.shrink(),
              ),
            ),
          ),
        ),
        ColoredBox(color: Colors.black.withValues(alpha: 0.18)),
        _NetworkPhoto(url: url, fit: BoxFit.contain),
      ],
    );
  }
}

class _Count extends StatelessWidget {
  const _Count({required this.text});

  final String text;

  @override
  Widget build(BuildContext context) {
    return DecoratedBox(
      decoration: BoxDecoration(color: Colors.black.withValues(alpha: 0.55), borderRadius: BorderRadius.circular(12)),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 4),
        child: Text(text, style: const TextStyle(fontSize: 12, fontWeight: FontWeight.w700, color: Colors.white)),
      ),
    );
  }
}

/// A photo from the internet: a soft placeholder while it loads, a broken
/// picture if it can't.
class _NetworkPhoto extends StatelessWidget {
  const _NetworkPhoto({required this.url, required this.fit});

  final String url;
  final BoxFit fit;

  @override
  Widget build(BuildContext context) {
    final p = VegukinPalette.of(context);
    Widget box(Widget child) => Container(
          height: 220,
          width: double.infinity,
          color: p.badge,
          alignment: Alignment.center,
          child: child,
        );
    return Image.network(
      url,
      fit: fit,
      width: double.infinity,
      loadingBuilder: (context, child, progress) => progress == null
          ? child
          : box(const SizedBox.square(dimension: 26, child: CircularProgressIndicator(strokeWidth: 2.5))),
      errorBuilder: (context, error, stack) => box(Icon(Icons.broken_image_outlined, size: 36, color: p.inkMuted)),
    );
  }
}

/// The photos full screen, on black: swipe between them, pinch to zoom.
class _PhotoViewer extends StatefulWidget {
  const _PhotoViewer({required this.urls, required this.first});

  final List<String> urls;
  final int first;

  @override
  State<_PhotoViewer> createState() => _PhotoViewerState();
}

class _PhotoViewerState extends State<_PhotoViewer> {
  late int _page = widget.first;
  late final _pages = PageController(initialPage: widget.first);

  @override
  void dispose() {
    _pages.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final urls = widget.urls;
    return AnnotatedRegion<SystemUiOverlayStyle>(
      value: SystemUiOverlayStyle.light,
      child: Scaffold(
        backgroundColor: Colors.black,
        body: Stack(
          fit: StackFit.expand,
          children: [
            PageView.builder(
              controller: _pages,
              itemCount: urls.length,
              onPageChanged: (i) => setState(() => _page = i),
              itemBuilder: (context, i) => InteractiveViewer(
                maxScale: 5,
                child: Center(
                  child: Image.network(
                    urls[i],
                    fit: BoxFit.contain,
                    errorBuilder: (context, error, stack) =>
                        const Icon(Icons.broken_image_outlined, size: 48, color: Colors.white54),
                  ),
                ),
              ),
            ),
            Positioned(
              top: 0,
              left: 0,
              right: 0,
              child: SafeArea(
                child: Padding(
                  padding: const EdgeInsets.all(4),
                  child: Row(
                    children: [
                      IconButton(
                        onPressed: () => Navigator.pop(context),
                        tooltip: MaterialLocalizations.of(context).closeButtonTooltip,
                        icon: const Icon(Icons.close_rounded, color: Colors.white),
                      ),
                      const Spacer(),
                      if (urls.length > 1)
                        Padding(
                          padding: const EdgeInsets.only(right: 12),
                          child: _Count(text: '${_page + 1} / ${urls.length}'),
                        ),
                    ],
                  ),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

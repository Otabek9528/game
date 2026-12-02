import 'dart:async';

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

/// A message's photos, whole and edge to edge: never cropped, no empty
/// bands beside them. One at the page's width; more side by side to swipe
/// through, the frame taking each photo's own shape as it comes into view.
/// A tap shows them full screen, to zoom.
class InboxPhotos extends StatefulWidget {
  const InboxPhotos({super.key, required this.urls});

  final List<String> urls;

  @override
  State<InboxPhotos> createState() => _InboxPhotosState();
}

class _InboxPhotosState extends State<InboxPhotos> {
  final _pages = PageController();

  /// Each photo's width ÷ height, once it has loaded.
  final _ratios = <int, double>{};
  final _streams = <(ImageStream, ImageStreamListener)>[];
  int _page = 0;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (_streams.isNotEmpty || widget.urls.length < 2) return;
    // The same images Image.network shows (one download): only their sizes.
    final config = createLocalImageConfiguration(context);
    for (var i = 0; i < widget.urls.length; i++) {
      final stream = NetworkImage(widget.urls[i]).resolve(config);
      final listener = ImageStreamListener(
        (info, _) {
          final ratio = info.image.width / info.image.height;
          info.dispose();
          if (mounted && _ratios[i] != ratio) setState(() => _ratios[i] = ratio);
        },
        onError: (_, _) {}, // The page shows the broken picture.
      );
      stream.addListener(listener);
      _streams.add((stream, listener));
    }
  }

  @override
  void dispose() {
    for (final (stream, listener) in _streams) {
      stream.removeListener(listener);
    }
    _pages.dispose();
    super.dispose();
  }

  void _open(int index) {
    Navigator.of(context).push(
      MaterialPageRoute<void>(fullscreenDialog: true, builder: (_) => _PhotoViewer(urls: widget.urls, first: index)),
    );
  }

  /// The frame's height for [width] where the pages are now: mid-swipe,
  /// between the two photos' heights.
  double _height(double width) {
    // 4:3 until a photo has loaded; a very tall or wide one is held to 1:2 or
    // 3:1, to keep the page usable.
    double at(int i) => width / (_ratios[i] ?? 4 / 3).clamp(0.5, 3.0);
    final position = _pages.hasClients && _pages.position.haveDimensions ? _pages.page! : _page.toDouble();
    final first = position.floor().clamp(0, widget.urls.length - 1);
    final second = position.ceil().clamp(0, widget.urls.length - 1);
    return at(first) + (at(second) - at(first)) * (position - first);
  }

  @override
  Widget build(BuildContext context) {
    final s = AppLocalizations.of(context);
    final p = VegukinPalette.of(context);
    final urls = widget.urls;
    Widget photo(int i, {BoxFit fit = BoxFit.contain}) => Semantics(
          button: true,
          image: true,
          label: s.inboxPhoto(i + 1, urls.length),
          child: GestureDetector(
            onTap: () => _open(i),
            child: _NetworkPhoto(url: urls[i], fit: fit),
          ),
        );

    if (urls.length == 1) {
      return ClipRRect(borderRadius: BorderRadius.circular(16), child: photo(0, fit: BoxFit.fitWidth));
    }
    return Column(
      children: [
        ClipRRect(
          borderRadius: BorderRadius.circular(16),
          child: LayoutBuilder(
            builder: (context, constraints) => AnimatedBuilder(
              animation: _pages,
              builder: (context, child) => SizedBox(
                key: const ValueKey('inbox-photos-frame'),
                height: _height(constraints.maxWidth),
                child: child,
              ),
              child: ColoredBox(
                color: p.badge,
                child: Stack(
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
          ),
        ),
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

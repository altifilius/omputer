import 'package:flutter/material.dart' hide ConnectionState;
import 'package:flutter_test/flutter_test.dart';
import 'package:omputer/controller.dart';
import 'package:omputer/models.dart';
import 'package:omputer/projects.dart';
import 'package:omputer/ui.dart';

class _NoRequests implements NativeAdapter {
  final calls = <String>[];
  @override Stream<Object?> get events => const Stream.empty();
  @override Future<Object?> invoke(String method, [Json? arguments]) async {
    calls.add(method);
    throw StateError('Preview must not request a transcript: $method');
  }
}

OmputerController _controller({Json? latest, bool indexed = true, String sourceProject = 'phone', bool includeSource = true}) =>
    OmputerController(adapter: _NoRequests())
      ..connection = ConnectionState.fromJson({'connected': true})
      ..snapshot = Snapshot.fromJson({
        'journalEpoch': 'epoch',
        'projects': [{'id': 'phone', 'name': 'Proje', 'activity': {
          'sessionId': 'source', 'lastAssistantText': '__HIDDEN_COMMENTARY__ Ham etkinlik metni',
        }}],
        'sessions': [if (includeSource) {'id': 'source', 'projectId': sourceProject, 'name': 'Oturum',
          'lastAssistantText': '__HIDDEN_COMMENTARY__ Ham oturum metni',
          if (indexed) 'answerSummary': {'generation': 'history', 'count': latest == null ? 0 : 1, 'latest': latest},
        }],
      });

Future<void> _mountActivity(WidgetTester tester, OmputerController controller) async {
  await tester.pumpWidget(MaterialApp(theme: omputerTheme(Brightness.light),
    home: ProjectScreen(controller: controller, projectId: 'phone')));
  await tester.pumpAndSettle();
  final scrollable = find.descendant(of: find.byType(CustomScrollView), matching: find.byType(Scrollable)).first;
  await tester.scrollUntilVisible(find.byKey(const PageStorageKey('activity:phone')), 300, scrollable: scrollable);
  await tester.tap(find.text('Son kaldığın yer'));
  await tester.pumpAndSettle();
}

void main() {
  test('modern empty answer index cannot expose a raw session preview', () {
    final c = _controller();
    expect(c.answerPreview(c.snapshot.sessions.single), isNull);
    expect((c.native as _NoRequests).calls, isEmpty);
    c.dispose();
  });
  testWidgets('expanded project activity uses the indexed answer rather than commentary', (tester) async {
    final c = _controller(latest: {'messageId': 'answer', 'preview': 'Güvenli etkinlik yanıtı'});
    await _mountActivity(tester, c);
    expect(find.textContaining('HIDDEN'), findsNothing);
    final activityAnswer = find.descendant(of: find.byKey(const PageStorageKey('activity:phone')),
      matching: find.byType(LocalMarkdown));
    expect(activityAnswer, findsOneWidget);
    expect(tester.widget<LocalMarkdown>(activityAnswer).data, 'Güvenli etkinlik yanıtı');
    await tester.tap(find.text('Son kaldığın yer'));
    await tester.pumpAndSettle();
    expect(activityAnswer, findsNothing);
    await tester.tap(find.text('Son kaldığın yer'));
    await tester.pumpAndSettle();
    expect(activityAnswer, findsOneWidget);
    expect(tester.takeException(), isNull);
    expect(c.loadedTranscript('source'), isNull);
    expect((c.native as _NoRequests).calls, isEmpty);
    await tester.pumpWidget(const SizedBox.shrink());
    c.dispose();
  });
  for (final (project, includeSource, latest) in <(String, bool, Json?)>[
    ('phone', true, null),
    ('other', true, null),
    ('other', true, {'messageId': 'foreign', 'preview': 'Başka projenin güvenli yanıtı'}),
    ('phone', false, null),
    ('phone', true, {'messageId': 'blank', 'preview': '   '}),
  ]) {
    testWidgets('expanded activity rejects empty or foreign source: $project/$includeSource/$latest', (tester) async {
      final c = _controller(sourceProject: project, includeSource: includeSource, latest: latest);
      await _mountActivity(tester, c);
      expect(find.textContaining('HIDDEN'), findsNothing);
      expect(find.descendant(of: find.byKey(const PageStorageKey('activity:phone')),
        matching: find.byType(LocalMarkdown)), findsNothing);
      expect((c.native as _NoRequests).calls, isEmpty);
      await tester.pumpWidget(const SizedBox.shrink());
      c.dispose();
    });
  }
  test('old PC session preview remains available without a modern index', () {
    final c = _controller(indexed: false);
    expect(c.answerPreview(c.snapshot.sessions.single), '__HIDDEN_COMMENTARY__ Ham oturum metni');
    c.dispose();
  });
}

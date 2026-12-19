import 'package:flutter_test/flutter_test.dart';
import 'package:omputer/controller.dart';
import 'answer_inbox_test.dart' show AnswerNative, answerController, answerSession;

void main() {
  for (final generation in ['history-one', 'history-two']) {
    test('snapshot-first reset preserves current authoritative generation $generation', () async {
      final native = AnswerNative();
      final c = await answerController(native);
      final old = c.snapshot.sessions.first;
      native.data = {...native.data, 'sequence': 12, 'sessions': [
        answerSession('one', 'first', count: 1, generation: generation),
      ]};
      native.stream.add({'type': 'snapshot', 'data': native.data});
      // NativeEventBuffer drains the latest authoritative snapshot before the
      // already-covered journal event from the same epoch.
      native.stream.add({'type': 'event', 'data': {'type': 'session.event',
        'sessionId': 'one', 'journalEpoch': 'epoch-one', 'sequence': 11,
        'data': {'type': 'transcript_reset'}}});
      final session = c.snapshot.sessions.single;
      final answer = await c.firstUnreadAnswer(session);
      expect(answer?.messageId, 'answer-1');
      expect(c.cachedAnswerReference(session, 'answer-1')?.ordinal, 1);
      if (generation != old.answerSummary!.generation) {
        await expectLater(c.firstUnreadAnswer(old), throwsA(isA<ControllerFailure>()));
      }
      c.dispose(); await native.stream.close();
    });
  }
  test('reset ahead of snapshot blocks references until changed source metadata arrives', () async {
    final native = AnswerNative();
    final c = await answerController(native);
    final old = c.snapshot.sessions.first;
    native.stream.add({'type': 'event', 'data': {'type': 'session.event',
      'sessionId': 'one', 'journalEpoch': 'epoch-one', 'sequence': 11,
      'data': {'type': 'transcript_reset'}}});
    await expectLater(c.firstUnreadAnswer(old), throwsA(isA<ControllerFailure>()));
    expect(c.cachedAnswerReference(old, 'answer-3'), isNull);
    native.data = {...native.data, 'sequence': 12, 'sessions': [
      answerSession('one', 'first', count: 1, generation: 'history-two'),
    ]};
    native.stream.add({'type': 'snapshot', 'data': native.data});
    expect((await c.firstUnreadAnswer(c.snapshot.sessions.single))?.messageId, 'answer-1');
    c.dispose(); await native.stream.close();
  });
}

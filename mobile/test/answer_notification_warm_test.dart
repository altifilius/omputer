import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:omputer/controller.dart';
import 'package:omputer/main.dart';
import 'package:omputer/models.dart';
import 'package:omputer/session.dart';
import 'package:omputer/ui.dart';
import 'answer_visibility_test.dart' show VisibilityNative, answer, reference, mountSession, unmountSession;

const historyWarning = 'Konuşmanın geçmişi değişti; seçili yanıt yeniden açılmalı. Son mesaja dönebilirsin.';

class DelayedReadNative extends VisibilityNative {
  final readStarted = Completer<void>();
  final releaseRead = Completer<void>();
  @override Future<Object?> invoke(String method, [Json? args]) async {
    if (method == 'answerRead') {
      if (!readStarted.isCompleted) readStarted.complete();
      await releaseRead.future;
    }
    return super.invoke(method, args);
  }
}

class LegacySourceNative extends VisibilityNative {
  LegacySourceNative(this.missing) {
    if (missing == 'generation') generation = '';
    if (missing == 'whitespace generation') generation = ' \t\n ';
    if (missing == 'whitespace epoch') epoch = ' \t\n ';
  }
  final String missing;
  @override Json get data {
    final value = super.data;
    if (missing == 'summary') {
      value['sessions'] = objects(value['sessions']).map((session) => session..remove('answerSummary')).toList();
    }
    if (missing == 'epoch') value.remove('journalEpoch');
    return value;
  }
}

class DelayedAnswersNative extends VisibilityNative {
  Completer<Json>? pendingAnswers;
  @override Future<Object?> invoke(String method, [Json? args]) async {
    if (method == 'request' && Uri.parse('${args?['path']}').path.endsWith('/answers') && pendingAnswers != null) {
      calls.add({'method': method, ...?args});
      return pendingAnswers!.future;
    }
    return super.invoke(method, args);
  }
}

void resetSource(VisibilityNative native) => native.stream.add({'type': 'event', 'data': {
  'type': 'session.event', 'sessionId': 'session', 'journalEpoch': native.epoch,
  'data': {'type': 'transcript_reset'},
}});

Matcher get historyChanged => throwsA(isA<ControllerFailure>().having((failure) => failure.code, 'code', 'history_changed'));

Future<OmputerController> openAnswerNotification(WidgetTester tester, VisibilityNative native) async {
  tester.view.physicalSize = const Size(400, 900);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(tester.view.resetDevicePixelRatio);
  tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
  final c = OmputerController(adapter: native);
  await c.initialize();
  final target = await c.firstUnreadAnswer(c.snapshot.sessions.single);
  await tester.pumpWidget(MaterialApp(theme: omputerTheme(Brightness.light),
    home: SessionScreen(controller: c, sessionId: 'session', initialAnswer: target)));
  await tester.pumpAndSettle();
  return c;
}

VisibilityNative deepHistory() {
  final native = VisibilityNative()..count = 60;
  native.messages..clear()..addAll([
    for (var n = 1; n <= native.count; n++) ...[
      {'id': 'user-$n', 'role': 'user', 'sequence': n * 2 - 1, 'revision': 1, 'content': 'İstek $n'},
      answer(n),
    ],
  ]);
  return native;
}

void main() {
  for (final retained in [false, true]) {
    test('source reset retires an in-flight first unread lookup with ${retained ? 'a retained' : 'no'} transcript', () async {
      final native = DelayedAnswersNative()..pendingAnswers = Completer<Json>();
      final c = OmputerController(adapter: native); await c.initialize();
      if (retained) c.retainTranscript('session');
      final old = c.snapshot.sessions.single;
      final lookup = c.firstUnreadAnswer(old);
      final rejected = expectLater(lookup, historyChanged);
      resetSource(native);
      native.pendingAnswers!.complete({'generation': 'history-one', 'count': 3,
        'answers': [reference(1), reference(2), reference(3)], 'hasMore': false});
      await rejected;
      expect(c.cachedAnswerReference(old, 'answer-1'), isNull);
      native.pendingAnswers = null;
      await expectLater(c.firstUnreadAnswer(c.snapshot.sessions.single), historyChanged);
      expect(native.calls.where((call) => '${call['path']}'.contains('/answers')), hasLength(1));
      native.snapshot();
      await expectLater(c.firstUnreadAnswer(c.snapshot.sessions.single), historyChanged,
        reason: 'Repeating the retired summary is not authoritative replacement metadata.');
      native.generation = 'history-two'; native.snapshot();
      expect((await c.firstUnreadAnswer(c.snapshot.sessions.single))!.messageId, 'answer-1');
      await expectLater(c.firstUnreadAnswer(old), historyChanged);
      expect(native.reads, isEmpty);
      c.dispose(); await native.stream.close();
    });

    test('source reset rejects cached references and read admission with ${retained ? 'a retained' : 'no'} transcript', () async {
      final native = VisibilityNative();
      final c = OmputerController(adapter: native); await c.initialize();
      if (retained) c.retainTranscript('session');
      final old = c.snapshot.sessions.single;
      expect((await c.firstUnreadAnswer(old))!.messageId, 'answer-1');
      final requests = native.calls.where((call) => '${call['path']}'.contains('/answers')).length;
      resetSource(native);
      expect(c.cachedAnswerReference(old, 'answer-1'), isNull);
      expect(c.cachedAnswerReference(old, 'answer-3'), isNull,
        reason: 'The stale summary.latest shortcut is retired with the reference cache.');
      await expectLater(c.firstUnreadAnswer(old), historyChanged);
      await expectLater(c.answerReferences(old), historyChanged);
      await expectLater(c.answerReferences(old, after: 2), historyChanged);
      await expectLater(c.markAnswerRead(old, old.answerSummary!.latest!), historyChanged);
      expect(native.reads, isEmpty);
      expect(native.calls.where((call) => '${call['path']}'.contains('/answers')), hasLength(requests));
      native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
      native.snapshot();
      await expectLater(c.firstUnreadAnswer(c.snapshot.sessions.single), historyChanged);
      native.generation = 'history-two'; native.snapshot();
      expect((await c.firstUnreadAnswer(c.snapshot.sessions.single))!.messageId, 'answer-1');
      c.dispose(); await native.stream.close();
    });
  }

  for (final replacement in ['generation', 'epoch']) {
    test('source reset recovers only after nonblank replacement $replacement metadata', () async {
      final native = VisibilityNative();
      final c = OmputerController(adapter: native); await c.initialize();
      resetSource(native);
      native.generation = ' \t\n '; native.snapshot();
      await expectLater(c.firstUnreadAnswer(c.snapshot.sessions.single), historyChanged);
      expect(c.cachedAnswerReference(c.snapshot.sessions.single, 'answer-3'), isNull);
      native.generation = 'history-one'; native.snapshot();
      await expectLater(c.firstUnreadAnswer(c.snapshot.sessions.single), historyChanged);
      if (replacement == 'epoch') { native.epoch = 'epoch-two'; }
      else { native.generation = 'history-two'; }
      native.snapshot();
      final current = c.snapshot.sessions.single;
      expect((await c.firstUnreadAnswer(current))!.messageId, 'answer-1');
      await c.markAnswerRead(current, current.answerSummary!.latest!);
      expect(c.unreadAnswerCount(current), 0);
      c.dispose(); await native.stream.close();
    });
  }

  test('source reset fences a cached lookup already awaiting delivery', () async {
    final native = VisibilityNative();
    final c = OmputerController(adapter: native); await c.initialize();
    final old = c.snapshot.sessions.single;
    await c.firstUnreadAnswer(old);
    final lookup = c.firstUnreadAnswer(old);
    final rejected = expectLater(lookup, historyChanged);
    resetSource(native);
    await rejected;
    expect(c.cachedAnswerReference(old, 'answer-1'), isNull);
    c.dispose(); await native.stream.close();
  });

  for (final fullyRead in [false, true]) {
    test('source reset fences the ${fullyRead ? 'no unread' : 'revised latest'} fast path awaiting delivery', () async {
      final native = VisibilityNative();
      native.sections = {'read': {'session:session': {
        'journalEpoch': native.epoch, 'generation': native.generation,
        ...reference(3, revision: fullyRead ? 1 : 0),
      }}};
      final c = OmputerController(adapter: native); await c.initialize();
      final old = c.snapshot.sessions.single;
      final lookup = c.firstUnreadAnswer(old);
      final rejected = expectLater(lookup, historyChanged);
      resetSource(native);
      await rejected;
      expect(native.calls.where((call) => '${call['path']}'.contains('/answers')), isEmpty);
      c.dispose(); await native.stream.close();
    });
  }

  test('source reset rejects a late read acknowledgement without any transcript cache', () async {
    final native = DelayedReadNative();
    final c = OmputerController(adapter: native); await c.initialize();
    final old = c.snapshot.sessions.single;
    final read = c.markAnswerRead(old, old.answerSummary!.latest!);
    expect(native.readStarted.isCompleted, isTrue);
    expect(c.loadedTranscript('session'), isNull);
    resetSource(native);
    native.releaseRead.complete();
    await read;
    expect(c.answerReadMarker('session'), isEmpty);
    c.dispose(); await native.stream.close();
  });

  testWidgets('source reset rejects delayed notification lookup before a conversation is mounted', (tester) async {
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    tester.binding.platformDispatcher.accessibilityFeaturesTestValue = FakeAccessibilityFeatures(disableAnimations: true);
    addTearDown(tester.binding.platformDispatcher.clearAccessibilityFeaturesTestValue);
    final native = DelayedAnswersNative()..pendingAnswers = Completer<Json>();
    final c = OmputerController(adapter: native);
    await tester.pumpWidget(OmputerApp(controller: c)); await tester.pumpAndSettle();
    native.stream.add({'type': 'navigate', 'data': {'sessionId': 'session', 'answer': true}});
    await tester.pump(); await tester.pump();
    expect(native.calls.where((call) => '${call['path']}'.contains('/answers')), hasLength(1));
    expect(c.loadedTranscript('session'), isNull);
    resetSource(native);
    native.pendingAnswers!.complete({'generation': 'history-one', 'count': 3,
      'answers': [reference(1), reference(2), reference(3)], 'hasMore': false});
    await tester.pumpAndSettle();
    expect(find.byType(SessionScreen), findsNothing);
    expect(c.loadedTranscript('session'), isNull);
    expect(native.reads, isEmpty);
    native.pendingAnswers = null;
    native.generation = 'history-two'; native.snapshot();
    native.stream.add({'type': 'navigate', 'data': {'sessionId': 'session', 'answer': true}});
    await tester.pumpAndSettle();
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(native.reads.single['generation'], 'history-two');
    await tester.pumpWidget(const SizedBox.shrink()); await tester.pumpAndSettle();
    await native.stream.close();
  });

  testWidgets('Inbox background return opens exact notification answer through native navigation', (tester) async {
    tester.binding.platformDispatcher.accessibilityFeaturesTestValue = FakeAccessibilityFeatures(disableAnimations: true);
    addTearDown(tester.binding.platformDispatcher.clearAccessibilityFeaturesTestValue);
    tester.view.physicalSize = const Size(400, 900); tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize); addTearDown(tester.view.resetDevicePixelRatio);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    final native = VisibilityNative();
    final c = OmputerController(adapter: native);
    await tester.pumpWidget(OmputerApp(controller: c)); await tester.pumpAndSettle();
    await tester.tap(find.text('Gelen kutusu')); await tester.pumpAndSettle();
    expect(native.reads, isEmpty);
    for (final state in [AppLifecycleState.inactive, AppLifecycleState.hidden, AppLifecycleState.paused]) {
      tester.binding.handleAppLifecycleStateChanged(state);
    }
    await tester.pumpAndSettle();
    final pending = Completer<Json>();
    native.pendingPage = pending;
    native.stream.add({'type': 'navigate', 'data': {'sessionId': 'session', 'answer': true}});
    for (final state in [AppLifecycleState.hidden, AppLifecycleState.inactive, AppLifecycleState.resumed]) {
      tester.binding.handleAppLifecycleStateChanged(state);
    }
    await tester.pump(); await tester.pump(); await tester.pump();
    expect(tester.widget<SessionScreen>(find.byType(SessionScreen)).initialAnswer!.messageId, 'answer-1');
    expect(native.reads, isEmpty);
    native.pendingPage = null;
    native.snapshot();
    native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
    pending.complete({'messages': [answer(3, text: 'STALE_PAGE')], 'hasMore': false});
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsNothing);
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(find.text('Yanıt 3'), findsNothing);
    expect(native.reads.single['messageId'], 'answer-1');
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    expect(c.unreadAnswerCount(c.snapshot.sessions.single), 2);
    await tester.pumpWidget(const SizedBox.shrink()); await tester.pumpAndSettle();
    await native.stream.close();
  });

  testWidgets('warm answer notification survives same-source authenticated history refresh', (tester) async {
    final native = VisibilityNative();
    final c = await openAnswerNotification(tester, native);
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(native.reads.single['messageId'], 'answer-1');
    for (final state in [AppLifecycleState.inactive, AppLifecycleState.hidden, AppLifecycleState.paused]) {
      tester.binding.handleAppLifecycleStateChanged(state);
    }
    native.snapshot();
    native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
    for (final state in [AppLifecycleState.hidden, AppLifecycleState.inactive, AppLifecycleState.resumed]) {
      tester.binding.handleAppLifecycleStateChanged(state);
    }
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsNothing,
      reason: 'A native bootstrap invalidates cache, not the selected source history.');
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(find.text('Yanıt 3'), findsNothing);
    expect(find.byType(LinearProgressIndicator), findsNothing);
    expect(native.reads.map((call) => call['messageId']), everyElement('answer-1'));
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    expect(c.unreadAnswerCount(c.snapshot.sessions.single), 2);
    await unmountSession(tester, c, native);
  });

  testWidgets('warm refresh reloads a cached deep answer without losing the live paging boundary', (tester) async {
    final native = deepHistory();
    final c = await openAnswerNotification(tester, native);
    final pagesBefore = native.calls.where((call) => '${call['path']}'.contains('/messages')).length;
    native.snapshot();
    native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsNothing);
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(find.text('Yanıt 60'), findsNothing);
    final refreshed = native.calls.where((call) => '${call['path']}'.contains('/messages')).skip(pagesBefore).toList();
    expect(refreshed, hasLength(2));
    expect(refreshed.any((call) => Uri.parse('${call['path']}').queryParameters['before'] == '3'), isTrue);
    await tester.tap(find.byTooltip('Canlı son mesaja dön'));
    await tester.pumpAndSettle();
    final list = find.byType(ListView).first;
    await tester.scrollUntilVisible(find.text('Önceki mesajları yükle'), 600,
      scrollable: find.descendant(of: list, matching: find.byType(Scrollable)).first);
    await tester.tap(find.text('Önceki mesajları yükle'));
    await tester.pumpAndSettle();
    final pages = native.calls.where((call) => '${call['path']}'.contains('/messages')).toList();
    expect(Uri.parse('${pages.last['path']}').queryParameters['before'], '71');
    expect(c.transcript('session').messages.containsKey('answer-35'), isTrue);
    await unmountSession(tester, c, native);
  });

  for (final pendingTargetPage in [false, true]) {
    testWidgets('warm refresh fences a stale ${pendingTargetPage ? 'target' : 'latest'} page before initial answer positioning', (tester) async {
      final native = deepHistory();
      final pending = Completer<Json>();
      native.pendingPage = pending;
      native.pendingBefore = pendingTargetPage ? 3 : null;
      tester.view.physicalSize = const Size(400, 900); tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize); addTearDown(tester.view.resetDevicePixelRatio);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      final c = OmputerController(adapter: native); await c.initialize();
      final target = await c.firstUnreadAnswer(c.snapshot.sessions.single);
      await tester.pumpWidget(MaterialApp(theme: omputerTheme(Brightness.light),
        home: SessionScreen(controller: c, sessionId: 'session', initialAnswer: target)));
      await tester.pump();
      expect(native.reads, isEmpty);
      native.pendingPage = null;
      native.snapshot();
      native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
      pending.complete({'messages': [answer(1, text: 'STALE_PAGE')], 'hasMore': false});
      await tester.pumpAndSettle();
      expect(find.text(historyWarning), findsNothing);
      expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
      expect(find.text('STALE_PAGE'), findsNothing);
      expect(find.byType(LinearProgressIndicator), findsNothing);
      expect(native.reads.map((call) => call['messageId']), ['answer-1']);
      expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
      await unmountSession(tester, c, native);
    });
  }

  testWidgets('deep target refresh never acknowledges the visible latest while the target reload is pending', (tester) async {
    final native = deepHistory();
    final c = await openAnswerNotification(tester, native);
    final pending = Completer<Json>();
    native.pendingBefore = 3; native.pendingPage = pending;
    native.snapshot();
    native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
    await tester.pump(); await tester.pump(); await tester.pump();
    expect(find.text(historyWarning), findsNothing);
    expect(find.byType(LinearProgressIndicator), findsOneWidget);
    expect(native.reads.map((call) => call['messageId']), ['answer-1']);
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    pending.complete({'messages': [
      {'id': 'user-1', 'role': 'user', 'sequence': 1, 'revision': 1, 'content': 'İstek 1'}, answer(1),
    ], 'hasMore': false});
    await tester.pumpAndSettle();
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(find.byType(LinearProgressIndicator), findsNothing);
    expect(native.reads.map((call) => call['messageId']), ['answer-1']);
    await unmountSession(tester, c, native);
  });

  for (final missing in ['summary', 'generation', 'epoch', 'whitespace generation', 'whitespace epoch']) {
    testWidgets('cache reset without source $missing keeps the legacy target invalidated', (tester) async {
      final native = LegacySourceNative(missing);
      final c = await mountSession(tester, native, initialMessageId: 'answer-1');
      if (missing == 'summary') expect(c.snapshot.sessions.single.answerSummary, isNull);
      if (missing == 'generation') expect(c.snapshot.sessions.single.answerSummary!.generation, isEmpty);
      if (missing == 'epoch') expect(c.snapshot.journalEpoch, isNull);
      if (missing == 'whitespace generation') expect(c.snapshot.sessions.single.answerSummary!.generation, ' \t\n ');
      if (missing == 'whitespace epoch') expect(c.snapshot.journalEpoch, ' \t\n ');
      expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
      final readCount = native.reads.length;
      native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
      await tester.pumpAndSettle();
      expect(find.text(historyWarning), findsOneWidget,
        reason: 'Without durable source identity a cache reset cannot prove the old source is still current.');
      expect(native.reads.length, readCount);
      await unmountSession(tester, c, native);
    });
  }

  testWidgets('late read acknowledgement cannot erase a genuine history-change warning', (tester) async {
    final native = DelayedReadNative();
    final c = await openAnswerNotification(tester, native);
    expect(native.readStarted.isCompleted, isTrue);
    expect(native.reads, isEmpty);
    native.generation = 'history-two';
    native.snapshot();
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsOneWidget);
    native.releaseRead.complete();
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsOneWidget);
    expect(c.answerReadMarker('session'), isEmpty);
    expect(c.unreadAnswerCount(c.snapshot.sessions.single), 3);
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    await unmountSession(tester, c, native);
  });

  testWidgets('late read acknowledgement from a retired branch cannot advance its marker', (tester) async {
    final native = DelayedReadNative();
    final c = await openAnswerNotification(tester, native);
    expect(native.readStarted.isCompleted, isTrue);
    native.stream.add({'type': 'event', 'data': {'type': 'session.event',
      'sessionId': 'session', 'journalEpoch': native.epoch, 'data': {'type': 'transcript_reset'}}});
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsOneWidget);
    native.releaseRead.complete();
    await tester.pumpAndSettle();
    expect(c.answerReadMarker('session'), isEmpty);
    expect(find.text(historyWarning), findsOneWidget);
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    await unmountSession(tester, c, native);
  });

  testWidgets('explicit same-source reconnect preserves a focused deep answer', (tester) async {
    final native = deepHistory();
    final c = await openAnswerNotification(tester, native);
    await c.reconnect();
    await tester.pumpAndSettle();
    expect(find.text(historyWarning), findsNothing);
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(find.text('Yanıt 60'), findsNothing);
    expect(find.byType(LinearProgressIndicator), findsNothing);
    expect(native.reads.map((call) => call['messageId']), everyElement('answer-1'));
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    await tester.tap(find.byTooltip('Canlı son mesaja dön'));
    await tester.pumpAndSettle();
    final list = tester.widget<ListView>(find.byType(ListView).first);
    expect(list.semanticChildCount, 51,
      reason: 'A refreshed live view must retain its contiguous latest window, not a disjoint cached target.');
    await unmountSession(tester, c, native);
  });

  testWidgets('warm refresh on a covered route does not read until the same target is uncovered', (tester) async {
    final native = VisibilityNative();
    final pending = Completer<Json>();
    native.pendingPage = pending;
    tester.view.physicalSize = const Size(400, 900); tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize); addTearDown(tester.view.resetDevicePixelRatio);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    final c = OmputerController(adapter: native); await c.initialize();
    final target = await c.firstUnreadAnswer(c.snapshot.sessions.single);
    await tester.pumpWidget(MaterialApp(theme: omputerTheme(Brightness.light),
      home: SessionScreen(controller: c, sessionId: 'session', initialAnswer: target)));
    await tester.pump();
    unawaited(showDialog<void>(context: tester.element(find.byType(SessionScreen)),
      builder: (_) => const AlertDialog(content: Text('Örtü'))));
    await tester.pump();
    native.pendingPage = null;
    native.snapshot();
    native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
    pending.complete({'messages': [answer(3, text: 'STALE_PAGE')], 'hasMore': false});
    await tester.pumpAndSettle();
    expect(native.reads, isEmpty);
    expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
    expect(find.text(historyWarning), findsNothing);
    Navigator.of(tester.element(find.text('Örtü'))).pop();
    await tester.pumpAndSettle();
    expect(find.text('Yanıt 1').hitTestable(), findsOneWidget);
    expect(native.reads.single['messageId'], 'answer-1');
    await unmountSession(tester, c, native);
  });

  testWidgets('disposed warm target loader cannot merge or acknowledge its stale target', (tester) async {
    final native = deepHistory();
    final pending = Completer<Json>();
    native.pendingBefore = 3; native.pendingPage = pending;
    tester.view.physicalSize = const Size(400, 900); tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize); addTearDown(tester.view.resetDevicePixelRatio);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    final c = OmputerController(adapter: native); await c.initialize();
    final target = await c.firstUnreadAnswer(c.snapshot.sessions.single);
    await tester.pumpWidget(MaterialApp(theme: omputerTheme(Brightness.light),
      home: SessionScreen(controller: c, sessionId: 'session', initialAnswer: target)));
    await tester.pump();
    native.snapshot();
    native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
    await tester.pump();
    await tester.pumpWidget(const SizedBox.shrink()); await tester.pump();
    final callCount = native.calls.length;
    pending.complete({'messages': [answer(1, text: 'STALE_PAGE')], 'hasMore': false});
    await tester.pumpAndSettle();
    expect(native.calls.length, callCount);
    expect(c.transcript('session').messages.containsKey('answer-1'), isFalse);
    expect(native.reads, isEmpty);
    expect(tester.takeException(), isNull);
    c.dispose(); await native.stream.close();
  });

  for (final replacement in ['epoch', 'answer generation', 'transcript_reset']) {
    testWidgets('pending target page cannot cross a genuine $replacement replacement', (tester) async {
      final native = deepHistory();
      final pending = Completer<Json>();
      native.pendingBefore = 3; native.pendingPage = pending;
      tester.view.physicalSize = const Size(400, 900); tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize); addTearDown(tester.view.resetDevicePixelRatio);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      final c = OmputerController(adapter: native); await c.initialize();
      final target = await c.firstUnreadAnswer(c.snapshot.sessions.single);
      await tester.pumpWidget(MaterialApp(theme: omputerTheme(Brightness.light),
        home: SessionScreen(controller: c, sessionId: 'session', initialAnswer: target)));
      await tester.pump();
      if (replacement == 'epoch') {
        native.epoch = 'epoch-two'; native.snapshot();
      } else if (replacement == 'answer generation') {
        native.generation = 'history-two'; native.snapshot();
      } else {
        native.stream.add({'type': 'event', 'data': {'type': 'session.event',
          'sessionId': 'session', 'journalEpoch': native.epoch, 'data': {'type': 'transcript_reset'}}});
      }
      await tester.pumpAndSettle();
      expect(find.text(historyWarning), findsOneWidget);
      pending.complete({'messages': [answer(1, text: 'STALE_PAGE')], 'hasMore': false});
      await tester.pumpAndSettle();
      expect(find.text(historyWarning), findsOneWidget);
      expect(c.transcript('session').messages.containsKey('answer-1'), isFalse);
      expect(find.text('STALE_PAGE'), findsNothing);
      expect(native.reads, isEmpty);
      expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
      await unmountSession(tester, c, native);
    });

    testWidgets('focused answer remains invalidated after genuine $replacement replacement', (tester) async {
      final native = VisibilityNative();
      final c = await openAnswerNotification(tester, native);
      final readCount = native.reads.length;
      if (replacement == 'epoch') {
        native.epoch = 'epoch-two';
        native.snapshot();
      } else if (replacement == 'answer generation') {
        native.generation = 'history-two';
        native.snapshot();
      } else {
        native.stream.add({'type': 'event', 'data': {'type': 'session.event',
          'sessionId': 'session', 'journalEpoch': native.epoch, 'data': {'type': 'transcript_reset'}}});
      }
      native.stream.add({'type': 'history_reset', 'data': <String, dynamic>{}});
      await tester.pumpAndSettle();
      expect(find.text(historyWarning), findsOneWidget);
      expect(native.reads.length, readCount);
      expect(native.readers.where((call) => call['atLatest'] == true), isEmpty);
      await unmountSession(tester, c, native);
    });
  }
}

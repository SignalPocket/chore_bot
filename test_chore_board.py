"""Offline integration checks using a temporary copy and temporary SQLite DB."""
import asyncio
import importlib.util
import os
from pathlib import Path
import shutil
import sqlite3
from time import perf_counter
from contextlib import closing
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, AsyncMock
from datetime import datetime, timedelta

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "test-deps"))
import discord


def semantic_payload(kwargs):
    # Keep existing rule/navigation assertions against the source view. V2 tests
    # separately inspect wire_payload/wire_result and actual serialized components.
    result=dict(kwargs)
    view=result.get('view')
    if isinstance(view,discord.ui.LayoutView) and hasattr(view,'source'):
        result.update(view=view.source,embed=getattr(view.source,'embed',None),content=view.notice)
    return result


class Response:
    def __init__(self):
        self.payload = None
        self.wire_payload = None
        self.acknowledged = False

    def is_done(self):
        return self.acknowledged

    async def defer(self, **kwargs):
        self.acknowledged = True

    async def send_message(self, *args, **kwargs):
        self.wire_payload = (args, kwargs)
        self.payload = (args, semantic_payload(kwargs))

    async def edit_message(self, **kwargs):
        self.wire_payload = kwargs
        self.payload = semantic_payload(kwargs)

    async def send_modal(self, modal):
        self.payload = modal


class Interaction:
    def __init__(self, user_id=10):
        self.user = SimpleNamespace(id=user_id, display_name=f"Person {user_id}")
        self.guild_id, self.channel_id = 1, 2
        self.guild = SimpleNamespace(get_member=lambda uid: SimpleNamespace(display_name=f"Person {uid}"))
        self.response = Response()
        self.followup = SimpleNamespace(send=self.response.send_message)
        self.result = None

    async def edit_original_response(self, **kwargs):
        self.wire_result = kwargs
        self.result = semantic_payload(kwargs)


class BoardTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._schema_temp = tempfile.TemporaryDirectory()
        cls._schema_path = Path(cls._schema_temp.name) / 'empty-schema.db'

    @classmethod
    def tearDownClass(cls):
        cls._schema_temp.cleanup()
        super().tearDownClass()

    async def asyncSetUp(self):
        setup_started = perf_counter()
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        shutil.copyfile(HERE / "sprig_bot.py", root / "sprig_bot.py")
        # Each test still gets a real, private disk DB and a fresh bot. Only
        # the empty schema is reused; no transaction/durability setting changes.
        cached = self._schema_path.exists() and os.getenv('SPRIG_TEST_COLD_START') != '1'
        if cached:
            shutil.copyfile(self._schema_path, root / 'sprig.db')
        env = patch.dict(os.environ, DISCORD_TOKEN='offline-test-placeholder', QUEST_TIMEZONE='America/New_York')
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location("sprig_offline", root / "sprig_bot.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        self.db = self.app.db
        if not self._schema_path.exists():
            self.db.commit()
            with closing(sqlite3.connect(self._schema_path)) as template:
                self.db.backup(template)
        self.ui = self.app.chore_ui
        self.dm = SimpleNamespace(send=AsyncMock())
        self.dm_patch = patch.object(self.app.bot, "get_user", return_value=self.dm)
        self.dm_patch.start()
        self.db.execute("INSERT INTO chore_board VALUES (1, '1', '2', '3')")
        self.db.execute("INSERT INTO quests (name, frequency, points) VALUES ('Fill dishwasher', 'daily', 5)")
        self.db.execute("INSERT INTO quests (name, frequency, points, assigned_to) VALUES ('My bathroom', 'weekly', 10, '10')")
        self.db.commit()
        self.db.executemany('INSERT INTO workspace_preferences VALUES(?,5)',[('10',),('301104023405199361',)])
        self.db.commit()
        self.setup_seconds = perf_counter() - setup_started

    async def asyncTearDown(self):
        self.dm_patch.stop()
        await self.app.bot.close()
        self.db.close()
        self.temp.cleanup()

    async def test_bootstrap_blank_and_legacy_database_use_real_migrations(self):
        # These paths always start without the cached schema, even in fast runs.
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as folder:
                path=Path(folder)/'sprig_bot.py'
                shutil.copyfile(HERE/'sprig_bot.py',path)
                if legacy:
                    with closing(sqlite3.connect(Path(folder)/'sprig.db')) as db:
                        db.executescript("CREATE TABLE users(id TEXT PRIMARY KEY,points INTEGER,streak INTEGER,last_completed TEXT);"
                            "INSERT INTO users VALUES('10',35,2,'2026-10-19');"
                            "CREATE TABLE quests(id INTEGER PRIMARY KEY,name TEXT,type TEXT,points INTEGER,assigned_to TEXT);"
                            "INSERT INTO quests VALUES(7,'Old task','weekly',5,'<@10>');")
                spec=importlib.util.spec_from_file_location('sprig_bootstrap_check',path)
                app=importlib.util.module_from_spec(spec)
                spec.loader.exec_module(app)
                try:
                    self.assertEqual(app.db.execute('PRAGMA integrity_check').fetchone(),('ok',))
                    tables={r[0] for r in app.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertTrue({'quests','users','completion_log','chore_revisions','reminder_deliveries','workspace_sessions'}<=tables)
                    self.assertEqual(app.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'chore_revision_%'").fetchone(),(21,))
                    if legacy:
                        self.assertEqual(app.db.execute('SELECT id,name,frequency,points,assigned_to FROM quests').fetchall(),[(7,'Old task','weekly',5,'10')])
                        self.assertEqual(app.db.execute('SELECT * FROM users').fetchall(),[('10',35,2,'2026-10-19')])
                    else:
                        self.assertEqual(app.db.execute('SELECT COUNT(*) FROM quests').fetchone(),(0,))
                        self.assertEqual(app.db.execute('SELECT COUNT(*) FROM users').fetchone(),(0,))
                finally:
                    await app.bot.close()
                    app.db.close()

    async def test_fixture_template_contains_schema_without_household_state(self):
        with closing(sqlite3.connect(self._schema_path)) as template:
            tables=[r[0] for r in template.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            for table in tables:
                with self.subTest(table=table):
                    self.assertEqual(template.execute('SELECT COUNT(*) FROM "'+table+'"').fetchone(),(0,))
            self.assertEqual(template.execute('PRAGMA synchronous').fetchone(),self.db.execute('PRAGMA synchronous').fetchone())

    async def test_release_report_gate_rejects_stale_incomplete_and_nonrelease_runs(self):
        import copy
        from run_tests import validate_release
        hashes={'source.py':'abc'};names=['test_one','test_two']
        valid={'suite':'full','success':True,'tests_run':2,'test_names':names,'skipped':0,'source_hashes':hashes}
        validate_release(valid,hashes,names)
        for changes in ({'suite':'focused'},{'suite':'server'},{'success':False},
                {'tests_run':1},{'test_names':['test_one']},{'skipped':1},
                {'source_hashes':{'source.py':'changed'}}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                validate_release(dict(copy.deepcopy(valid),**changes),hashes,names)
        for invalid in (None,[],{},'not a report'):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                validate_release(invalid,hashes,names)

    async def test_test_inventory_has_no_shadowed_names_or_identical_bodies(self):
        import ast
        from collections import Counter
        tree=ast.parse((HERE/'test_chore_board.py').read_text(encoding='utf-8'))
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='BoardTests')
        methods=[n for n in cls.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name.startswith('test_')]
        self.assertEqual(len(methods),len({n.name for n in methods}),'Duplicate names hide tests from discovery')
        bodies=Counter(ast.dump(ast.Module(body=n.body,type_ignores=[]),include_attributes=False) for n in methods)
        self.assertTrue(all(count==1 for count in bodies.values()),'Identical test bodies should be consolidated')

    async def test_dated_future_claim_does_not_take_today_and_becomes_due_owner(self):
        d=self.ui.dated;w=self.ui.workspace;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.assertIn('Claimed',d.change(20,1,day,'day','claim',d.snapshot(1,day,'day')))
            self.assertEqual(w.ownership(1),(None,None))
            self.assertIsNone(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone())
            self.assertIn(1,[q[0] for q in w.Browse(20,'mine',tab='week').entries])
            self.assertIn(1,[q[0] for q,uid in self.ui.planning.project(day,20)])
        with self.clock('2026-10-22T09:00:00'):
            self.app.reset_due_quests();self.assertEqual(w.ownership(1),('20','dated'))
            context=self.ui.Context(Interaction(20));await self.app.bot.get_command('done').callback(context,1)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='20'").fetchone(),(5,))
        with self.clock('2026-10-23T09:00:00'):
            self.app.reset_due_quests();self.assertEqual(w.ownership(1),(None,None))

    async def test_current_occurrence_reassign_and_drop_preserve_ongoing_owner(self):
        owner=301104023405199361;w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),('10',))
            current_day,current_slot=self.ui.dated.key(2)
            self.assertTrue(self.ui.dated.current_due(2,current_day,current_slot),(current_day,current_slot,self.ui.ready(2),self.ui.dated.slots(2)))
            reassign=self.ui.ReassignView(owner,qid=2,expected=self.ui.reassign_snapshot(2))
            scopes=next(c for c in reassign.children if isinstance(c,discord.ui.Select) and c.placeholder=='For how long?')
            self.assertIn('Just this time',[option.label for option in scopes.options])
            self.assertIn('regular owner',self.ui.reassign(2,20,'occurrence',self.ui.reassign_snapshot(2),actor=owner))
            self.assertEqual(w.ownership(2),('20','dated'))
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),('10',))

            drop=self.ui.DropChoreView(20,2,self.ui.snapshot(2))
            release=next(c for c in drop.children if getattr(c,'label',None)=='Confirm drop')
            await release.callback(Interaction(20))
            self.assertEqual(w.ownership(2),(None,'dated'))
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),('10',))

            self.assertIn('regular owner',self.ui.reassign(2,20,'occurrence',self.ui.reassign_snapshot(2),actor=owner))
            card=w.Card(owner,2,lambda:w.Dashboard(owner),Interaction().guild)
            proxy=next(c for c in card.children if str(getattr(c,'label','')).startswith('Done for '))
            request=Interaction(owner);await proxy.callback(request)
            confirm=next(c for c in request.response.payload['view'].children if getattr(c,'label',None)=='Confirm')
            await confirm.callback(Interaction(owner))
            self.assertEqual(self.db.execute('SELECT completed,assigned_to FROM quests WHERE id=2').fetchone(),(1,'10'))
            self.assertEqual(self.db.execute('SELECT user_id,actor_id FROM completion_log WHERE quest_id=2').fetchall(),[('20',str(owner))])
            self.assertNotIn(2,[row[0][0] for row in w.Attention(owner).entries])
            reset_after=self.db.execute('SELECT reset_after FROM quests WHERE id=2').fetchone()[0]
        with self.clock((datetime.fromisoformat(reset_after)+timedelta(seconds=1)).isoformat()):
            self.app.reset_due_quests()
            self.assertEqual(w.ownership(2),('10','assignment'))

    async def test_drop_ongoing_chore_offers_current_occurrence_without_changing_future_owner(self):
        with self.clock('2026-10-20T10:00:00'):
            view=self.ui.DropChoreView(10,2,self.ui.snapshot(2))
            labels=[getattr(c,'label',None) for c in view.children]
            self.assertIn('Drop just this occurrence',labels)
            self.assertIn('Drop ongoing assignment',labels)
            event=Interaction(10)
            await next(c for c in view.children if getattr(c,'label',None)=='Drop just this occurrence').callback(event)
            self.assertEqual(self.ui.workspace.ownership(2),(None,'dated'))
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),('10',))

    async def test_dated_am_pm_independent_claim_skip_undo_and_later_repeats(self):
        d=self.ui.dated;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            for actor,slot in ((10,'am'),(20,'pm')):
                self.assertIn('Claimed',d.change(actor,1,day,slot,'claim',d.snapshot(1,day,slot)))
            before=d.record(1,day,'am')
            self.assertIn('Skipped',d.change(10,1,day,'am','skip',d.snapshot(1,day,'am')))
            undo=d.undo_id(10,1,day,'am');self.assertIn('undone',d.undo(10,undo))
            self.assertEqual(d.record(1,day,'am')[:3],before[:3])
            self.assertEqual(d.record(1,day,'pm')[2],'20')
        with self.clock('2026-10-22T09:00:00'):
            self.assertEqual(self.ui.workspace.ownership(1),('10','dated'))
        with self.clock('2026-10-22T13:00:00'):
            self.assertEqual(self.ui.workspace.ownership(1),('20','dated'))
        with self.clock('2026-10-23T09:00:00'):
            self.assertIsNone(d.active(1))

    async def test_dated_skip_suppresses_only_selected_date_reminders_and_calendar(self):
        d=self.ui.dated;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.assertIn('Skipped',d.change(20,1,day,'day','skip',d.snapshot(1,day,'day')))
            sid=d.undo_id(20,1,day,'day')
            self.assertTrue(self.ui.ready(1))
            self.assertNotIn(1,[q[0] for q,uid in self.ui.planning.project(day)])
            self.assertEqual(self.ui.weekly_owner(1),'10')
        with self.clock('2026-10-22T09:00:00'):
            self.assertFalse(self.ui.ready(1))
            context=self.ui.Context(Interaction());await self.app.bot.get_command('done').callback(context,1)
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())
            self.assertIn('undone',d.undo(20,sid));self.assertTrue(self.ui.ready(1))
        with self.clock('2026-10-23T09:00:00'):
            self.assertTrue(self.ui.ready(1))

    async def test_dated_competing_claims_stale_away_and_invalid_dates_are_rejected(self):
        d=self.ui.dated;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            expected=d.snapshot(1,day,'day')
            self.assertIn('Claimed',d.change(10,1,day,'day','claim',expected))
            self.assertIn('changed',d.change(20,1,day,'day','claim',expected))
            self.assertIn('already has',d.change(20,1,day,'day','claim',d.snapshot(1,day,'day')))
            self.assertIn('future',d.change(10,1,datetime(2026,10,20).date(),'day','skip',d.snapshot(1,day,'day')))
            self.assertIn('future',d.change(10,1,day,'pm','claim',d.snapshot(1,day,'pm')))
            self.ui.attendance.add(20,'2026-10-23','2026-10-23','away','Trip')
            away=datetime(2026,10,23).date()
            self.assertIn('away',d.change(20,1,away,'day','claim',d.snapshot(1,away,'day')))

    async def test_dated_skip_undo_privacy_aba_boundary_and_atomic_rollback(self):
        d=self.ui.dated;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.assertIn('Skipped',d.change(10,1,day,'day','skip',d.snapshot(1,day,'day')))
            sid=d.undo_id(10,1,day,'day');before=d.record(1,day,'day')
            self.assertIn('Only',d.undo(20,sid))
            self.db.execute("CREATE TRIGGER fail_dated_undo BEFORE UPDATE ON dated_occurrence_changes BEGIN SELECT RAISE(ABORT,'rollback'); END");self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):d.undo(10,sid)
            self.assertEqual(d.record(1,day,'day'),before)
            self.db.execute('DROP TRIGGER fail_dated_undo');self.db.commit()
            self.assertIn('undone',d.undo(10,sid));self.assertIn('already',d.undo(10,sid))
            d.change(10,1,day,'day','skip',d.snapshot(1,day,'day'));second=d.undo_id(10,1,day,'day')
            self.assertNotEqual(sid,second)
        with self.clock('2026-10-23T00:00:00'):
            self.assertIn('ended',d.undo(10,second))

    async def test_dated_actual_private_buttons_claim_skip_bottom_undo_and_date_labels(self):
        d=self.ui.dated;w=self.ui.workspace;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            source=w.FutureOccurrence(10,1,day,'day');panel=w.render(source)
            self.assertIn('Thu Oct 22, 2026',source.embed.description)
            claim=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Claim just this time')
            await claim.callback(Interaction(20));self.assertIsNone(d.record(1,day,'day'))
            event=Interaction();await claim.callback(event);panel=event.wire_result['view']
            skip=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Skip just this time')
            event=Interaction();await skip.callback(event);panel=event.wire_result['view']
            self.assertNotIsInstance(panel.source,w.Confirm)
            undo=panel.children[-1].accessory;self.assertEqual(undo.label,'↶ Undo')
            await undo.callback(Interaction());self.assertEqual(d.record(1,day,'day')[1],'claim')
            context=w.recovery.bookmark(panel.source);restored=w.recovery.restore(10,context,None)
            self.assertIsInstance(restored,w.FutureOccurrence)
            self.assertEqual(restored.recovery_context['day'],'2026-10-22')

    async def test_dated_calendar_day_and_weekly_list_open_exact_occurrence_choices(self):
        w=self.ui.workspace;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            source=self.ui.planning.Day(10,day);event=Interaction()
            await source.calendar_details[0][1](event,1)
            slots=event.response.wire_payload['view'];self.assertIsInstance(slots.source,w.FutureSlots)
            event=Interaction();await next(c for c in slots.walk_children() if getattr(c,'label',None)=='PM').callback(event)
            self.assertIn('PM',event.response.wire_payload['view'].source.embed.description)
            source=w.Browse(10,'pickup',tab='week');panel=w.render(source)
            button=next(row.children[0] for row in self.chore_button_rows(panel) if 'Fill dishwasher' in row.children[0].label)
            event=Interaction();await button.callback(event)
            self.assertIsInstance(event.response.wire_payload['view'].source,w.Card)
            self.assertLessEqual(event.response.wire_payload['view'].total_children_count,40)

    async def test_dated_workload_counts_exact_claims_and_excludes_only_skipped_slots(self):
        d=self.ui.dated;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            d.change(20,1,day,'pm','claim',d.snapshot(1,day,'pm'))
            before=self.ui.insights.calculate(7)
            self.assertEqual(before['people']['20']['planned'],5)
            self.assertIn('Skipped',d.change(10,1,day,'am','skip',d.snapshot(1,day,'am')))
            after=self.ui.insights.calculate(7)
            self.assertEqual(before['planned_total']-after['planned_total'],5)
            rows=self.ui.planning.project(day,20);self.assertIn(1,[q[0] for q,uid in rows])
            view=self.ui.planning.Day(20,day,mine=True)
            self.assertIn('AM: Skipped',view.embed.fields[0].value)
            self.assertIn('PM:',view.embed.fields[0].value)

    async def test_dated_weekday_validation_sunday_handoff_dst_and_schedule_edit_guard(self):
        d=self.ui.dated
        with self.clock('2026-10-21T09:00:00'):
            self.ui.create_chore('Friday only','friday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Friday only'").fetchone()[0]
            wrong=datetime(2026,10,22).date();right=datetime(2026,10,23).date()
            self.assertIn('future',d.change(10,qid,wrong,'day','claim',d.snapshot(qid,wrong,'day')))
            self.assertIn('Claimed',d.change(10,qid,right,'day','claim',d.snapshot(qid,right,'day')))
            self.assertIn('Release dated',self.ui.update_chore(qid,'Friday only','daily','5','',self.ui.snapshot(qid)))
            sunday=datetime(2026,11,1).date()
            self.assertIn('Claimed',d.change(20,1,sunday,'day','claim',d.snapshot(1,sunday,'day')))
            self.assertEqual(d.when(sunday,'day').strftime('%z'),'-0400')
        with self.clock('2026-11-01T09:00:00'):
            self.assertEqual(self.ui.workspace.ownership(1),('20','dated'))
        with self.clock('2026-11-02T09:00:00'):
            self.assertIsNone(d.owner(1))

    async def test_dated_reminders_follow_target_date_and_later_trip_without_releasing_signup(self):
        d=self.ui.dated;p=self.ui.planning;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T08:00:00'):
            d.change(20,1,day,'day','claim',d.snapshot(1,day,'day'))
            p.save_reminders(20,True,'09:00',p.settings(20))
        with self.clock('2026-10-21T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
        with self.clock('2026-10-22T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
            self.assertIn('Fill dishwasher',self.dm.send.call_args.args[0])
            self.ui.attendance.add(20,'2026-10-22','2026-10-22','away','Trip')
            self.assertIsNone(d.owner(1));self.assertEqual(d.record(1,day,'day')[1],'claim')

    async def test_dated_future_claim_release_and_persistence_use_no_points_or_current_claim(self):
        d=self.ui.dated;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            d.change(20,1,day,'day','claim',d.snapshot(1,day,'day'))
            other=sqlite3.connect(Path(self.temp.name)/'sprig.db')
            try:self.assertEqual(other.execute('SELECT state,actor FROM dated_occurrences').fetchone(),('claim','20'))
            finally:other.close()
            self.assertIn('Only',d.change(10,1,day,'day','drop',d.snapshot(1,day,'day')))
            self.assertIn('released',d.change(20,1,day,'day','drop',d.snapshot(1,day,'day')))
            self.assertIsNone(d.owner(1,d.when(day,'day')))
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())

    async def test_dated_owner_overrides_old_claim_and_can_be_reassigned_dropped_and_traded(self):
        d=self.ui.dated;w=self.ui.workspace;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            d.change(20,1,day,'day','claim',d.snapshot(1,day,'day'))
        with self.clock('2026-10-22T09:00:00'):
            self.assertEqual(w.ownership(1),('20','dated'))
            self.assertEqual(self.ui.owned_scope(1),('20','dated'))
            self.assertIn('reassigned',self.ui.reassign(1,30,'occurrence',self.ui.reassign_snapshot(1),actor=10))
            self.assertEqual(w.ownership(1),('30','dated'))
            self.assertIsNone(self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchone())
            self.db.execute("INSERT INTO quests(name,frequency,points) VALUES('Trade daily','daily',5)")
            qid=self.db.execute("SELECT id FROM quests WHERE name='Trade daily'").fetchone()[0]
            self.db.execute('INSERT INTO claims VALUES(?,?)',(qid,'40'));self.db.commit()
            text=self.ui.propose_trade(30,1,qid,self.ui.trade_snapshot(1),self.ui.trade_snapshot(qid))
            self.assertIn('Trade',text)
            trade=self.db.execute('SELECT id FROM chore_trades ORDER BY id DESC').fetchone()[0]
            self.assertIn('accepted',self.ui.respond_trade(40,trade,'accept'))
            self.assertEqual(w.ownership(1),('40','dated'))
            self.assertEqual(w.ownership(qid),('30','occurrence'))
            self.assertIn('released',self.ui.drop_chore(40,1,self.ui.snapshot(1)))
            self.assertIsNone(d.owner(1))
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_dated_household_summary_and_recovery_keep_date_slot_and_parent(self):
        d=self.ui.dated;w=self.ui.workspace;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            d.change(20,1,day,'day','claim',d.snapshot(1,day,'day'))
            rows=self.ui.responsibility_rows(0)
            self.assertTrue(any(row[0]=='20' and 'Thu Oct 22' in row[2] for row in rows))
            source=w.FutureOccurrence(10,1,day,'day',back=lambda:w.Browse(10,'pickup',tab='week',query='dishwasher'))
            context=w.recovery.bookmark(source)
            self.assertEqual(context['parent']['state']['query'],'dishwasher')
            restored=w.recovery.restore(10,context,None)
            self.assertEqual(restored.recovery_context['parent']['state']['query'],'dishwasher')

    async def test_dated_skip_undo_remains_at_list_bottom_after_leaving_date_card(self):
        d=self.ui.dated;w=self.ui.workspace;day=datetime(2026,10,22).date()
        with self.clock('2026-10-21T09:00:00'):
            d.change(10,1,day,'day','skip',d.snapshot(1,day,'day'))
            self.assertIsNotNone(d.latest_undo(10))
            source=w.Browse(10,'pickup',query='dishwasher');panel=w.render(source)
            undo=panel.children[-1].accessory
            self.assertIn('Thu Oct 22',panel.children[-1].children[0].content)
            event=Interaction();await undo.callback(event)
            self.assertEqual(event.wire_result['view'].source.state['query'],'dishwasher')
            self.assertIsNone(d.latest_undo(10))
            self.assertEqual(d.record(1,day,'day')[1],'released')
            d.change(10,1,day,'day','skip',d.snapshot(1,day,'day'))
        with self.clock('2026-10-23T00:00:00'):
            self.assertIsNone(d.latest_undo(10))

    def controls_preserved(self,source,panel,original):
        wire=list(panel.walk_children())
        for item in original:
            if isinstance(item,discord.ui.Button):
                if item.label in ('Refresh','Refresh / Resume'):continue
                if item.label=='Dashboard' and any(getattr(c,'label',None)=='🏠' for c in wire):continue
                if item not in wire and not any(item in getattr(control,'_sprig_menu_actions',())+getattr(control,'_sprig_more_actions',()) for control in wire):return False
            elif isinstance(item,(discord.ui.Select,discord.ui.UserSelect)):
                if item in wire:continue
                if item.placeholder=='Choose a chore' and (getattr(source,'qid',None) is not None or getattr(source,'selected',None) is not None):continue
                if not any(getattr(c,'label',None)==(item.placeholder or 'Choose an option').rstrip('… .') or getattr(c,'_sprig_choice_source',None)==item.custom_id for c in wire):return False
        return True

    def wire_actions(self,panel):
        return [item for item in panel.walk_children() if isinstance(item,discord.ui.Button)]+[action for item in panel.walk_children() for action in getattr(item,'_sprig_menu_actions',())+getattr(item,'_sprig_more_actions',())]

    async def activate(self,panel,label,event):
        button=next((item for item in panel.walk_children() if isinstance(item,discord.ui.Button) and (item.label==label or (label=='Back' and item.label in ('Back to list','Back to chores')) or (label=='⚙' and item.label=='Settings'))),None)
        if button is not None:return await button.callback(event)
        more=next((c for c in panel.walk_children() if any(b.label==label for b in getattr(c,'_sprig_more_actions',()))),None)
        if more is not None:
            await more.callback(event)
            value=getattr(event,'wire_result',None) or event.response.wire_payload
            value=value[1] if isinstance(value,tuple) else value
            if not value or 'view' not in value:return
            if not isinstance(value['view'].source,self.ui.workspace.ChoreMore):return
            return await self.activate(self.rendered(event),label,event)
        for picker in panel.walk_children():
            for index,action in enumerate(getattr(picker,'_sprig_menu_actions',())):
                if action.label==label:
                    event.data={'component_type':3,'values':[str(index)]}
                    picker._values=[str(index)]
                    return await picker.callback(event)
        for picker in panel.walk_children():
            if isinstance(picker,discord.ui.Select):
                option=next((o for o in picker.options if o.label==label),None)
                if option:
                    picker._values=[option.value]
                    event.data={'component_type':3,'values':[option.value]}
                    return await picker.callback(event)
        self.fail('Action missing: '+label)

    def rendered(self,event):
        value=getattr(event,'wire_result',None) or event.response.wire_payload
        return (value[1] if isinstance(value,tuple) else value)['view']

    async def test_shorter_claim_is_one_tap_and_stays_open_to_finish(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            source=w.Browse(10,'pickup');panel=w.render(source)
            row=next(row for row in self.chore_button_rows(panel) if 'Fill dishwasher' in row.children[0].label)
            first,second=Interaction(),Interaction()
            await asyncio.gather(row.children[1].callback(first),row.children[1].callback(second))
            self.assertEqual(w.ownership(1),('10','occurrence'))
            panel=self.rendered(first);self.assertIsInstance(panel.source,w.Card)
            self.assertTrue(any(isinstance(c,discord.ui.Select) and c.placeholder=='Actions…' for c in panel.walk_children()))
            self.assertTrue(any(isinstance(c,discord.ui.Select) and c.placeholder=='Actions…' for c in panel.walk_children()))
            self.assertFalse(any(getattr(c,'label',None)=='Just this occurrence' for c in panel.walk_children()))
            done=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Done')
            await done.callback(Interaction())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))

    async def test_shorter_inline_choices_and_help_pages_stay_on_original_screen(self):
        w=self.ui.workspace
        event=Interaction();await w.present(event,w.ListLength(10));panel=self.rendered(event)
        labels=[getattr(c,'label',None) for c in panel.walk_children()]
        self.assertNotIn('Items per page',labels)
        await self.activate(panel,'3 items',Interaction())
        self.assertEqual(w.page_size(10),3)
        event=Interaction();await w.present(event,w.Guide(10));panel=self.rendered(event)
        picker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select))
        self.assertEqual(picker.placeholder,'What would you like to do?')
        event=Interaction();event.data={'component_type':3,'values':['Finish a chore']};picker._values=['Finish a chore']
        await picker.callback(event);panel=self.rendered(event)
        self.assertIsInstance(panel.source,w.Guide)
        self.assertEqual(panel.source.recovery_context['topic'],'Finish a chore')
        self.assertLessEqual(panel.total_children_count,40)

    async def test_shorter_repeating_grid_preselects_exact_cells_and_saves_replacement_once(self):
        r=self.ui.repeating;w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            r.save(10,1,[0],['am'],r.snapshot(1));r.save(10,1,[1],['pm'],r.snapshot(1))
            event=Interaction();await w.present(event,w.Repeating(10,1));panel=self.rendered(event)
            self.assertTrue(any(getattr(c,'label',None)=='✓ Mon · AM' for c in panel.walk_children()))
            for label in ('✓ Mon · AM','Wed · AM'):
                event=Interaction();await next(c for c in panel.walk_children() if getattr(c,'label',None)==label).callback(event);panel=self.rendered(event)
            event=Interaction();await next(c for c in panel.walk_children() if getattr(c,'label',None)=='Save repeating days').callback(event)
            self.assertIsInstance(self.rendered(event).source,w.Repeating)
            self.assertEqual(r.slots(1),[(1,'pm','10'),(2,'am','10')])
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_shorter_repeating_replacement_conflicts_rollback_and_stale_edits_preserve_others(self):
        r=self.ui.repeating
        with self.clock('2026-10-21T09:00:00'):
            r.save(10,1,[0],['day'],r.snapshot(1));r.save(20,1,[2],['day'],r.snapshot(1))
            before=r.slots(1);expected=r.snapshot(1)
            self.assertIn('already',r.replace(10,1,[(2,'day')],expected));self.assertEqual(r.slots(1),before)
            self.db.execute("CREATE TRIGGER fail_pattern_replace BEFORE INSERT ON repeating_signup_changes BEGIN SELECT RAISE(ABORT,'rollback'); END");self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):r.replace(10,1,[(4,'day')],expected)
            self.assertEqual(r.slots(1),before)
            self.db.execute('DROP TRIGGER fail_pattern_replace');self.db.commit()
            self.assertIn('saved',r.replace(10,1,[(4,'day')],expected))
            self.assertIn('changed',r.replace(10,1,[],expected))
            self.assertIn('20',[uid for _,_,uid in r.slots(1)])

    async def test_shorter_checklist_direct_toggles_twelve_steps_and_duplicate_tap_safety(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-21T09:00:00'):
            p.save_plan(2,'10','\n'.join('Step '+str(n) for n in range(12)),p.plan(2))
            event=Interaction();await w.present(event,p.Checklist(10,2));panel=self.rendered(event)
            self.assertFalse(any('Select all finished' in str(getattr(c,'label','')) for c in panel.walk_children()))
            for n in range(12):
                button=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Step '+str(n))
                first=Interaction();await button.callback(first);panel=self.rendered(first)
                if n==0:await button.callback(Interaction())
                self.assertEqual(len(p.checked(2)),n+1)
                self.assertLessEqual(panel.total_children_count,40)
            done=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Done')
            await done.callback(Interaction())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))

    async def test_shorter_home_today_preserves_surrounding_trip_and_is_atomic(self):
        a=self.ui.attendance;w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            a.add(20,'2026-10-19','2026-10-25','away','Trip')
            before=a.today_snapshot(['20'],self.app.now_local())
            self.db.execute("CREATE TRIGGER fail_today BEFORE INSERT ON availability_quick_changes BEGIN SELECT RAISE(ABORT,'rollback'); END");self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):a.mark_today(10,['20'],'home',before,self.app.now_local())
            self.assertEqual(a.today_snapshot(['20'],self.app.now_local()),before)
            self.db.execute('DROP TRIGGER fail_today');self.db.commit()
            event=Interaction();await w.present(event,w.Trips(10,event.guild,['20']));panel=self.rendered(event)
            button=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Home today')
            wrong=Interaction(20);await button.callback(wrong)
            self.assertFalse(a.at(20,self.app.now_local()))
            event=Interaction();await button.callback(event)
            self.assertTrue(a.at(20,self.app.now_local()))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_quick_changes').fetchone(),(1,))
            self.assertFalse(a.at(20,self.app.now_local()-timedelta(days=1)))
            self.assertFalse(a.at(20,self.app.now_local()+timedelta(days=1)))
            self.assertIn('changed',a.mark_today(10,['20'],'home',before,self.app.now_local()))
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_shorter_usual_schedule_direct_days_and_one_save_with_stale_protection(self):
        a=self.ui.attendance;w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            source=w.UsualSchedule(10,['20'],mode='weekly',days=[0,2]);event=Interaction();await w.present(event,source);panel=self.rendered(event)
            for label in ('✓ Wed','Fri'):
                event=Interaction();await next(c for c in panel.walk_children() if getattr(c,'label',None)==label).callback(event);panel=self.rendered(event)
            save=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Save usual schedule')
            event=Interaction();await save.callback(event)
            self.assertIsInstance(self.rendered(event).source,w.Trips)
            self.assertEqual(a.profile(20)[:2],('weekly','[0, 4]'))
            await save.callback(Interaction())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_default_changes').fetchone(),(1,))

    async def test_shorter_schedule_edit_opens_direct_frequency_choices_and_prefilled_form(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            panel=w.render(w.Card(10,2));event=Interaction()
            await self.activate(panel,'Change schedule',event)
            panel=self.rendered(event)
            self.assertTrue(any(o.label=='Daily' for c in panel.walk_children() if isinstance(c,discord.ui.Select) for o in c.options))
            event=Interaction();await self.activate(panel,'Daily',event)
            modal=event.response.payload
            self.assertEqual(modal.name.default,'My bathroom');self.assertEqual(modal.frequency,'daily')
            self.assertEqual(modal.points.default,'10')

    async def test_shorter_checklist_keeps_eighty_character_steps_and_month_navigation_unambiguous(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-21T09:00:00'):
            item='Save '+('x'*75)
            self.assertEqual(len(item),80)
            p.save_plan(2,'5',item,p.plan(2))
            panel=w.render(p.Checklist(10,2))
            step=next(c for c in panel.walk_children() if hasattr(c,'_sprig_checklist_step'))
            self.assertEqual(step.label,item)
            self.assertEqual(step.style,discord.ButtonStyle.secondary)
            self.assertEqual(str(step.emoji),'⬜')
            month=w.render(p.Calendar(10,day=self.ui.timing.now().date(),mode='month'))
            self.assertEqual(sum(getattr(c,'label',None)=='Next >' for c in month.walk_children()),1)
            self.assertLessEqual(month.total_children_count,40)

    async def test_dashboard_button_has_consistent_primary_color_across_screens(self):
        w=self.ui.workspace
        views=[w.Browse(10,'mine'),w.Browse(10,'pickup'),w.Card(10,1),w.Points(10),w.Guide(10)]
        for source in views:
            with self.subTest(screen=type(source).__name__):
                panel=w.render(source)
                if isinstance(source,w.Card):
                    self.assertTrue(any(getattr(c,'label',None) in ('Back to list','Back to chores') for c in panel.walk_children()));continue
                buttons=[c for c in panel.walk_children() if getattr(c,'label',None)=='🏠']
                self.assertEqual(len(buttons),1)
                self.assertEqual(buttons[0].style,discord.ButtonStyle.primary)
        source=w.View(10);source.embed=discord.Embed(title='Imported controls')
        source.add_item(discord.ui.Button(label='Dashboard',style=discord.ButtonStyle.danger))
        panel=w.render(source)
        self.assertEqual(next(c for c in panel.walk_children() if getattr(c,'label',None)=='🏠').style,discord.ButtonStyle.primary)

    async def test_update_notice_version_and_eastern_timestamp(self):
        import chore_board
        from datetime import timezone
        self.assertEqual(chore_board.APP_VERSION,'2.11.0')
        cases = (
            (datetime(2026,10,21,18,40,tzinfo=timezone.utc),'October 21, 2026 at 2:40 PM EDT'),
            (datetime(2026,12,2,2,5,tzinfo=timezone.utc),'December 1, 2026 at 9:05 PM EST'),
            (datetime(2026,11,1,5,30,tzinfo=timezone.utc),'November 1, 2026 at 1:30 AM EDT'),
            (datetime(2026,11,1,6,30,tzinfo=timezone.utc),'November 1, 2026 at 1:30 AM EST'),
        )
        for at, stamp in cases:
            with self.subTest(at=at):
                self.assertEqual(chore_board.update_notice(at),
                    'Sprig has been updated to version 2.11.0. Open /chores for fresh controls.'
                    +'\nWhat’s new: Send today’s household chore list from the completed morning review.'
                    +'\nAnnounced '+stamp+' (Eastern time).')
        with self.assertRaises(ValueError):
            chore_board.update_notice(datetime(2026,10,21))

    async def test_update_notice_summary_is_short_and_shared_by_all_announcements(self):
        import chore_board
        summary=chore_board.RELEASE_SUMMARY
        self.assertTrue(summary.strip())
        self.assertLessEqual(len(summary),160)
        self.assertNotIn('\n',summary)
        with patch.object(chore_board,'RELEASE_SUMMARY','Faster chore controls.'):
            notice=chore_board.update_notice()
        self.assertIn('What’s new: Faster chore controls.',notice)
        self.assertNotIn(summary,notice)

    async def test_update_notice_once_per_release_concurrent_and_no_mentions(self):
        import chore_board
        self.ui.set_announcement_mode(301104023405199361,True,self.ui.announcement_mode())
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=1),send=AsyncMock(return_value=SimpleNamespace(id=30)))
        before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','users','claims','completion_log')}
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            await asyncio.gather(self.ui.announce_update(),self.ui.announce_update())
            self.assertEqual(await self.ui.announce_update(),'already_attempted')
        channel.send.assert_awaited_once()
        args,kwargs=channel.send.call_args
        self.assertEqual(len(args),1)
        self.assertTrue(args[0].startswith(chore_board.UPDATE_NOTICE+'\nWhat’s new: '+chore_board.RELEASE_SUMMARY+'\nAnnounced '))
        self.assertIn('(Eastern time).',args[0])
        self.assertEqual(kwargs['allowed_mentions'].to_dict(),{'parse':[]})
        self.assertEqual(self.db.execute('SELECT status,message_id FROM update_announcements').fetchall(),[('sent','30')])
        self.assertEqual(before,{t:self.db.execute('SELECT * FROM '+t).fetchall() for t in before})
        with patch.object(chore_board,'current_release',return_value='b'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            self.assertEqual(await self.ui.announce_update(),'sent')
        self.assertEqual(channel.send.await_count,2)

    async def test_update_notice_restart_keeps_delivery_record(self):
        import chore_board
        self.ui.set_announcement_mode(301104023405199361,True,self.ui.announcement_mode())
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=1),send=AsyncMock(return_value=SimpleNamespace(id=30)))
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            await self.ui.announce_update()
        spec=importlib.util.spec_from_file_location('sprig_notice_restarted',self.app.__file__)
        restarted=importlib.util.module_from_spec(spec);spec.loader.exec_module(restarted)
        try:
            with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(restarted.bot,'get_channel',return_value=channel):
                self.assertEqual(await restarted.chore_ui.announce_update(),'already_attempted')
            channel.send.assert_awaited_once()
        finally:
            await restarted.bot.close();restarted.db.close()

    async def test_update_notice_uncertain_send_never_retries(self):
        import chore_board
        self.ui.set_announcement_mode(301104023405199361,True,self.ui.announcement_mode())
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=1),send=AsyncMock(side_effect=TimeoutError('reply lost')))
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            with self.assertLogs('discord.sprig',level='ERROR'):
                self.assertEqual(await self.ui.announce_update(),'failed_uncertain')
            self.assertEqual(await self.ui.announce_update(),'already_attempted')
        channel.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM update_announcements').fetchone(),('failed_uncertain',))

    async def test_update_notice_missing_release_setup_and_wrong_channel_send_nothing(self):
        import chore_board
        self.ui.set_announcement_mode(301104023405199361,True,self.ui.announcement_mode())
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=99),send=AsyncMock())
        with patch.object(chore_board,'current_release',return_value=None):
            self.assertEqual(await self.ui.announce_update(),'no_release')
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            self.assertEqual(await self.ui.announce_update(),'wrong_channel')
            self.db.execute("UPDATE chore_board SET message_id='pending'");self.db.commit()
            self.assertEqual(await self.ui.announce_update(),'not_configured')
            self.db.execute('DELETE FROM chore_board');self.db.commit()
            self.assertEqual(await self.ui.announce_update(),'not_configured')
        channel.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM update_announcements').fetchone(),(0,))

    async def test_update_notice_channel_lookup_rechecks_canonical_location(self):
        import chore_board
        self.ui.set_announcement_mode(301104023405199361,True,self.ui.announcement_mode())
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=1),send=AsyncMock())
        async def changed(cid):
            self.db.execute("UPDATE chore_board SET channel_id='4'");self.db.commit()
            return channel
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=None),patch.object(self.app.bot,'fetch_channel',side_effect=changed):
            self.assertEqual(await self.ui.announce_update(),'changed')
        channel.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM update_announcements').fetchone(),(0,))

    async def test_update_notice_ready_hook_and_failure_do_not_interrupt_startup(self):
        from unittest.mock import Mock
        loop=SimpleNamespace(is_running=Mock(return_value=True),start=Mock())
        with patch('builtins.print'),patch.object(self.app,'quest_reset_loop',loop),patch.object(self.ui,'announce_update',new_callable=AsyncMock) as announce:
            await self.app.on_ready();announce.assert_awaited_once()
            announce.side_effect=RuntimeError('announcement unavailable')
            with self.assertLogs('discord.sprig',level='ERROR'):
                await self.app.on_ready()
        loop.start.assert_not_called()

    async def test_update_notice_release_detection_rejects_invalid_git_and_timeout(self):
        import chore_board,subprocess
        for output in ('', 'not-a-sha', 'a'*40+' extra'):
            with patch('subprocess.run',return_value=SimpleNamespace(stdout=output)):
                self.assertIsNone(chore_board.current_release(Path(self.temp.name)))
        with patch('subprocess.run',side_effect=subprocess.TimeoutExpired('git',3)):
            self.assertIsNone(chore_board.current_release(Path(self.temp.name)))
        with patch('subprocess.run',return_value=SimpleNamespace(stdout='a'*40+'\n')):
            self.assertEqual(chore_board.current_release(Path(self.temp.name)),'a'*40)

    async def test_announcement_controls_are_owner_only_including_forged_callbacks(self):
        w=self.ui.workspace;owner=301104023405199361
        self.assertIn('Update announcements',[getattr(c,'label',None) for c in w.Dashboard(owner).children])
        self.assertNotIn('Update announcements',[getattr(c,'label',None) for c in w.Dashboard(10).children])
        denied=w.Announcements(10)
        self.assertNotIn('Announce this update',[getattr(c,'label',None) for c in denied.children])
        view=w.Announcements(owner)
        for label in ('Turn automatic on','Announce this update'):
            event=Interaction(10)
            await next(c for c in view.children if getattr(c,'label',None)==label).callback(event)
            self.assertTrue(event.response.wire_payload[1]['ephemeral'])
        self.assertIn('Only ginaria',self.ui.set_announcement_mode(10,True,(False,0)))
        self.assertEqual(await self.ui.announce_update(manual_actor=10),'owner_only')
        self.assertEqual(self.ui.announcement_mode(),(False,0))

    async def test_announcement_mode_quiet_default_toggle_stale_and_persistence(self):
        import chore_board
        owner=301104023405199361
        self.assertEqual(self.ui.announcement_mode(),(False,0))
        with patch.object(chore_board,'current_release') as release:
            self.assertEqual(await self.ui.announce_update(),'disabled');release.assert_not_called()
        self.assertIn('on',self.ui.set_announcement_mode(owner,True,(False,0)))
        self.assertIn('changed',self.ui.set_announcement_mode(owner,False,(False,0)))
        self.assertEqual(self.ui.announcement_mode(),(True,1))
        self.ui.set_announcement_mode(owner,False,(True,1))
        spec=importlib.util.spec_from_file_location('sprig_quiet_restart',self.app.__file__)
        restarted=importlib.util.module_from_spec(spec);spec.loader.exec_module(restarted)
        try:
            self.assertEqual(restarted.chore_ui.announcement_mode(),(False,2))
            self.assertEqual(await restarted.chore_ui.announce_update(),'disabled')
        finally:
            await restarted.bot.close();restarted.db.close()

    async def test_manual_announcement_confirmation_cancel_owner_checks_and_dedup(self):
        import chore_board
        w=self.ui.workspace;owner=301104023405199361
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=1),send=AsyncMock(return_value=SimpleNamespace(id=30)))
        view=w.Announcements(owner)
        button=next(c for c in view.children if getattr(c,'label',None)=='Announce this update')
        event=Interaction(owner);await button.callback(event)
        confirm=event.response.payload['view']
        self.assertIn('<#2>',confirm.embed.description)
        self.assertIn(chore_board.UPDATE_NOTICE,confirm.embed.description)
        self.assertIn('What’s new: '+chore_board.RELEASE_SUMMARY,confirm.embed.description)
        event=Interaction(owner);await next(c for c in confirm.children if getattr(c,'label',None)=='Cancel').callback(event)
        channel.send.assert_not_awaited()
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            save=next(c for c in confirm.children if getattr(c,'label',None)=='Confirm')
            wrong=Interaction(10);await save.callback(wrong)
            channel.send.assert_not_awaited()
            event=Interaction(owner);await save.callback(event)
            self.assertIsInstance(event.wire_result['view'],w.LayoutPanel)
            await save.callback(Interaction(owner))
        channel.send.assert_awaited_once()
        self.assertEqual(self.ui.announcement_mode(),(False,0))

    async def test_automatic_announcement_cancels_if_owner_turns_it_off_during_lookup(self):
        import chore_board
        owner=301104023405199361
        self.ui.set_announcement_mode(owner,True,(False,0))
        channel=SimpleNamespace(id=2,guild=SimpleNamespace(id=1),send=AsyncMock())
        async def fetch(cid):
            self.ui.set_announcement_mode(owner,False,self.ui.announcement_mode())
            return channel
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=None),patch.object(self.app.bot,'fetch_channel',side_effect=fetch):
            self.assertEqual(await self.ui.announce_update(),'changed')
        channel.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM update_announcements').fetchone(),(0,))

    async def test_manual_announcement_rechecks_confirmed_destination_after_acknowledgement(self):
        import chore_board
        w=self.ui.workspace;owner=301104023405199361
        channel=SimpleNamespace(id=4,guild=SimpleNamespace(id=1),send=AsyncMock())
        view=w.Announcements(owner);event=Interaction(owner)
        await next(c for c in view.children if getattr(c,'label',None)=='Announce this update').callback(event)
        confirm=event.response.payload['view']
        async def change_during_ack():
            self.db.execute("UPDATE chore_board SET channel_id='4'");self.db.commit()
        event=Interaction(owner);event.response.defer=AsyncMock(side_effect=change_during_ack)
        with patch.object(chore_board,'current_release',return_value='a'*40),patch.object(self.app.bot,'get_channel',return_value=channel):
            await next(c for c in confirm.children if getattr(c,'label',None)=='Confirm').callback(event)
        channel.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM update_announcements').fetchone(),(0,))

    async def test_announcement_expired_confirmation_recovers_without_posting(self):
        w=self.ui.workspace;owner=301104023405199361
        panel=w.render(w.Announcements(owner))
        event=Interaction(owner)
        await next(c for c in panel.walk_children() if getattr(c,'label',None)=='Announce this update').callback(event)
        confirmation=event.response.wire_payload['view']
        save=next(c for c in confirmation.walk_children() if getattr(c,'label',None)=='Confirm')
        w.recovery.live.clear()
        event=Interaction(owner);await save.callback(event)
        self.assertIsInstance(event.response.payload['view'],w.Announcements)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM update_announcements').fetchone(),(0,))
        self.assertEqual(self.ui.announcement_mode(),(False,0))

    async def test_announcement_preferences_do_not_invalidate_chore_actions(self):
        recovery=self.ui.workspace.recovery
        before=recovery.fingerprint()
        self.ui.set_announcement_mode(301104023405199361,True,self.ui.announcement_mode())
        self.db.execute("INSERT INTO update_announcements VALUES(?, '1','2','sent','30')",('a'*40,));self.db.commit()
        self.assertEqual(recovery.fingerprint(),before)

    async def test_pickup_uses_framed_two_line_rows_and_keeps_slot_information(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            panel=w.render(w.Browse(10,'pickup'))
            card=next(c for c in panel.children if isinstance(c,discord.ui.Container))
            row=self.pickup_rows(panel)[0]
            self.assertIn('Fill dishwasher',row.children[0].label)
            self.assertIn('AM slot',row.children[0].label)
            self.assertNotIn('Needs someone',row.children[0].label)
            self.assertNotIn('Due now',row.children[0].label)
            self.assertEqual([b.label for b in card.children[0].children[1:]],['Claim','Skip'])
            self.assertFalse(card.spoiler)


    async def audit9_queue(self,*actions):
        # Queue real callbacks behind the production mutation lock, in each
        # tested order, without wall-clock sleeps or replacing DB operations.
        tasks=[]
        async with self.ui.mutation_lock:
            for action,event in actions:
                tasks.append(asyncio.create_task(action(event)))
                for _ in range(3):await asyncio.sleep(0)
        await asyncio.gather(*tasks)

    def calendar_sections(self,panel):
        return [row for frame in panel.children if isinstance(frame,discord.ui.Container)
                for row in frame.children if isinstance(row,discord.ui.Section)]

    def chore_button_rows(self,panel):
        return [row for frame in panel.children if isinstance(frame,discord.ui.Container)
                for row in frame.children if isinstance(row,discord.ui.ActionRow)]

    def row_action(self,panel,name='',label='Done'):
        return next(button for row in self.chore_button_rows(panel) if name in row.children[0].label
                    for button in row.children if button.label==label)

    def source_picker(self,view):
        # Exercise retained source mutation callbacks; wire button navigation has
        # separate tests below. This keeps the ownership/safety checks intact.
        source=getattr(view,'source',view)
        picker=getattr(source,'action_picker',None) or getattr(source,'step_picker',None) or next(c for c in source.children if isinstance(c,(discord.ui.Select,discord.ui.UserSelect)))
        if not getattr(picker,'_test_source_values',False):
            original=picker.callback
            async def choose(event):
                if getattr(event,'data',{}).get('component_type')==3:picker._values=event.data['values']
                await original(event)
            picker.callback=choose;picker._test_source_values=True
        return picker

    async def claim_once(self,card,event):
        await next(c for c in card.children if getattr(c,'label',None)=='Claim').callback(event)
        self.assertIsInstance(event.response.payload['view'],self.ui.workspace.Card)

    def pickup_rows(self,panel):
        return self.chore_button_rows(panel)

    async def test_pickup_details_opens_card_without_claiming_and_card_claim_still_works(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            p.save_plan(1,'5','Load cups',p.plan(1))
            row=next(r for r in self.pickup_rows(w.render(w.Browse(10,'pickup'))) if 'Fill dishwasher' in r.children[0].label)
            self.assertTrue(row.children[0].label)
            before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','users','claims','completion_log')}
            event=Interaction();await row.children[0].callback(event)
            card=event.response.payload['view'];self.assertEqual(card.qid,1)
            self.assertEqual(before,{t:self.db.execute('SELECT * FROM '+t).fetchall() for t in before})
            await self.claim_once(card,Interaction())
            self.assertEqual(self.ui.owned_scope(1),('10','occurrence'))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM users').fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            self.assertEqual(p.checked(1),set())


    async def test_pickup_details_keeps_filtered_page_and_rejects_wrong_person(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for n in range(6):self.ui.create_chore(f'Details {n}','daily','5','Instructions')
            source=w.Browse(10,'pickup',query='Details',page=1)
            row=self.pickup_rows(w.render(source))[0]
            event=Interaction(20);await row.children[0].callback(event)
            self.assertTrue(event.response.wire_payload[1]['ephemeral'])
            event=Interaction();await row.children[0].callback(event)
            card=event.response.payload['view'];self.assertEqual(card.qid,source.entries[5][0])
            event=Interaction();await next(c for c in card.children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertEqual(event.response.payload['view'].state['query'],'Details')
            self.assertEqual(event.response.payload['view'].state['page'],1)


    async def test_pickup_details_for_due_future_next_week_and_away_stays_readable(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Future Friday','friday','5','')
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away')
            for tab in ('week','next'):
                panel=w.render(w.Browse(10,'pickup',tab=tab));rows=self.pickup_rows(panel)
                self.assertTrue(rows)
                self.assertTrue(all(not r.children[0].disabled for r in rows))
                claims=[c for c in panel.walk_children() if getattr(c,'label',None)=='Claim']
                if tab=='week':
                    claim=next(c for c in claims if not c.disabled)
                    rejected=Interaction();await claim.callback(rejected)
                    self.assertIn("You're away today",rejected.response.payload['content'])
                else:self.assertTrue(all(c.disabled for c in claims))
                event=Interaction();await rows[0].children[0].callback(event)
                card=event.response.payload['view']
                self.assertIsInstance(card,w.Card)
                self.assertEqual(card.recovery_context['offset'],int(tab=='next'))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM claims').fetchone(),(0,))


    async def test_pickup_details_expired_screen_restores_without_claiming(self):
        w=self.ui.workspace
        panel=w.render(w.Browse(10,'pickup'))
        button=self.pickup_rows(panel)[0].children[0]
        w.recovery.live.clear();event=Interaction();await button.callback(event)
        self.assertEqual(event.response.payload['view'].state['area'],'pickup')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM claims').fetchone(),(0,))

    async def test_pickup_details_right_side_controls_fit_discord_and_match_each_chore(self):
        w=self.ui.workspace
        def count(items):
            return sum(1+count(i.get('components',[]))+count([i['accessory']] if i.get('accessory') else []) for i in items)
        with self.clock('2026-10-20T10:00:00'):
            for n in range(16):self.ui.create_chore(f'Details {n:02}','daily','5','')
            source=w.Browse(10,'pickup',query='Details',page=1)
            panel=w.render(source);rows=self.pickup_rows(panel)
            self.assertEqual(len(rows),5);self.assertLessEqual(count(panel.to_components()),40)
            for row,entry in zip(rows,source.entries[5:10]):
                self.assertTrue(row.children[0].label)
                event=Interaction();await row.children[0].callback(event)
                self.assertEqual(event.response.payload['view'].qid,entry[0])


    async def test_audit10_completion_drop_archive_and_move_during_lookup_cancel(self):
        p=self.ui.planning
        with self.clock('2026-10-20T09:00:00'):
            for index,action in enumerate(('done','drop','archive','move','choose_day','away')):
                with self.subTest(action=action):
                    self.db.execute('UPDATE quests SET completed=1,reset_after=NULL');self.db.commit()
                    self.ui.create_chore('Lookup cancellation '+action,'weekly','5','')
                    qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                    self.ui.reassign(qid,10,'assignment',self.ui.reassign_snapshot(qid))
                    value=f'09:{index:02d}';self.app.now_local.return_value=datetime(2026,10,20,9,index,tzinfo=self.app.QUEST_TIMEZONE)
                    p.save_reminders(10,True,value,p.settings(10));self.dm.send.reset_mock()
                    async def fetch(uid):
                        if action=='done':await self.ui.PersonalView(10,'mine',selected=qid).act(Interaction(),'done')
                        elif action=='drop':self.ui.drop_chore(10,qid,self.ui.snapshot(qid))
                        elif action=='archive':
                            self.db.execute("INSERT INTO archived_chores VALUES(?,'10','test')",(qid,));self.db.commit()
                        elif action=='move':
                            self.db.execute("INSERT INTO occurrence_moves VALUES(?,'2026-10-21')",(qid,));self.db.commit()
                        elif action=='choose_day':self.ui.update_chore(qid,'Lookup cancellation '+action,'wednesday','5','',self.ui.snapshot(qid))
                        else:self.ui.attendance.add(10,'2026-10-20','2026-10-20','away','Trip')
                        return self.dm
                    with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
                    self.dm.send.assert_not_awaited()
                    self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries WHERE user_id=? AND slot=?',('10','2026-10-20 '+value)).fetchone(),('canceled',))
            self.assertEqual(self.db.execute('SELECT points FROM completion_log').fetchall(),[(5,)])

    async def test_audit10_reassignment_during_lookup_follows_recipient_optin(self):
        p=self.ui.planning;dms={uid:SimpleNamespace(send=AsyncMock()) for uid in (10,20)}
        with self.clock('2026-10-20T09:00:00'):
            for uid in (10,20):p.save_reminders(uid,True,'09:00',p.settings(uid))
            async def fetch(uid):
                if uid==10:self.ui.reassign(2,20,'assignment',self.ui.reassign_snapshot(2))
                return dms[uid]
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
        dms[10].send.assert_not_awaited();dms[20].send.assert_awaited_once()
        self.assertIn('My bathroom',dms[20].send.call_args.args[0])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_audit10_trade_during_lookup_rebuilds_both_people_lists(self):
        p=self.ui.planning;dms={uid:SimpleNamespace(send=AsyncMock()) for uid in (10,20)}
        with self.clock('2026-10-20T09:00:00'):
            self.ui.reassign(1,20,'assignment',self.ui.reassign_snapshot(1))
            self.ui.propose_trade(10,2,1,self.ui.trade_snapshot(2),self.ui.trade_snapshot(1))
            for uid in (10,20):p.save_reminders(uid,True,'09:00',p.settings(uid))
            async def fetch(uid):
                if uid==10:self.assertIn('accepted',self.ui.respond_trade(20,1,'accept'))
                return dms[uid]
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
        for uid,yes,no in ((10,'Fill dishwasher','My bathroom'),(20,'My bathroom','Fill dishwasher')):
            dms[uid].send.assert_awaited_once();text=dms[uid].send.call_args.args[0]
            self.assertIn(yes,text);self.assertNotIn(no,text)

    async def test_audit10_restored_work_during_lookup_is_included(self):
        p=self.ui.planning
        with self.clock('2026-10-20T09:00:00'):
            self.ui.reassign(1,10,'assignment',self.ui.reassign_snapshot(1))
            self.db.execute("INSERT INTO archived_chores VALUES(2,'10','test')");self.db.commit()
            p.save_reminders(10,True,'09:00',p.settings(10))
            async def fetch(uid):
                self.db.execute('DELETE FROM archived_chores WHERE quest_id=2');self.db.commit()
                return self.dm
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
        text=self.dm.send.call_args.args[0];self.assertIn('Fill dishwasher',text);self.assertIn('My bathroom',text)

    async def test_audit10_skip_and_keep_overdue_are_distinguished(self):
        p=self.ui.planning
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute('UPDATE quests SET completed=1,reset_after=NULL');self.db.commit()
            for policy in ('keep','skip'):
                self.ui.create_chore('Monday '+policy,'monday','5','')
                qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                self.ui.reassign(qid,10,'assignment',self.ui.reassign_snapshot(qid));self.ui.timing.set_policy(qid,policy)
            p.save_reminders(10,True,'09:00',p.settings(10))
        with self.clock('2026-10-21T09:00:00'):await p.send_due_reminders()
        text=self.dm.send.call_args.args[0];self.assertIn('Monday keep',text);self.assertNotIn('Monday skip',text)

    async def test_audit10_separate_am_pm_completion_and_owners(self):
        p=self.ui.planning;dms={uid:SimpleNamespace(send=AsyncMock()) for uid in (10,20)}
        with self.clock('2026-10-20T09:00:00'):
            self.db.execute('UPDATE quests SET completed=1,reset_after=NULL');self.db.commit()
            ids={}
            for uid,freq,name in ((10,'daily-am','Morning dishes'),(20,'daily-pm','Evening dishes')):
                self.ui.create_chore(name,freq,'5','');qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0];ids[uid]=qid
                self.ui.reassign(qid,uid,'assignment',self.ui.reassign_snapshot(qid))
                p.save_reminders(uid,True,'09:00,13:00',p.settings(uid))
            with patch.object(self.app.bot,'get_user',side_effect=lambda uid:dms[uid]):await p.send_due_reminders()
            dms[10].send.assert_awaited_once();dms[20].send.assert_not_awaited()
            await self.ui.PersonalView(10,'mine',selected=ids[10]).act(Interaction(),'done')
            dms[10].send.reset_mock()
        with self.clock('2026-10-20T13:00:00'):
            with patch.object(self.app.bot,'get_user',side_effect=lambda uid:dms[uid]):await p.send_due_reminders()
        dms[10].send.assert_not_awaited();dms[20].send.assert_awaited_once()
        self.assertIn('Evening dishes',dms[20].send.call_args.args[0])

    async def test_audit10_week_handoff_uses_new_weekly_owner(self):
        p=self.ui.planning;dms={uid:SimpleNamespace(send=AsyncMock()) for uid in (10,20)}
        with self.clock('2026-10-20T09:00:00'):
            self.db.execute('UPDATE quests SET completed=1,reset_after=NULL WHERE id=2');self.db.commit()
            self.ui.signup(10,1,self.ui.week_key());self.ui.signup(20,1,self.ui.week_key(1))
            for uid in (10,20):p.save_reminders(uid,True,'17:59,18:00',p.settings(uid))
        with patch.object(self.app.bot,'get_user',side_effect=lambda uid:dms[uid]):
            with self.clock('2026-10-25T17:59:00'):await p.send_due_reminders()
            dms[10].send.assert_awaited_once();dms[20].send.assert_not_awaited();dms[10].send.reset_mock()
            with self.clock('2026-10-25T18:00:00'):await p.send_due_reminders()
        dms[10].send.assert_not_awaited();dms[20].send.assert_awaited_once()

    async def test_audit10_rotation_and_trip_exceptions_follow_actual_day(self):
        p=self.ui.planning
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2")
            self.db.execute("INSERT INTO alternating_members VALUES('20')");self.db.commit()
            p.save_reminders(20,True,'09:00,10:00,11:00',p.settings(20))
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
            self.ui.attendance.add(20,'2026-10-21','2026-10-21','home','Traded day')
        with self.clock('2026-10-21T10:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once();self.dm.send.reset_mock()
            self.db.execute('UPDATE availability_exceptions SET active=0');self.db.commit()
        with self.clock('2026-10-21T11:00:00'):
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
        with self.clock('2026-10-28T09:00:00'):
            self.ui.attendance.add(20,'2026-10-28','2026-10-28','away','Trip')
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
        with self.clock('2026-10-29T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once()

    async def test_audit10_chosen_and_alternating_chore_days_are_respected(self):
        p=self.ui.planning
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute('UPDATE quests SET completed=1,reset_after=NULL');self.db.commit()
            for name,freq in (('Away Monday','away:monday'),('Home Monday','home:monday'),('Wednesday chore','wednesday')):
                self.ui.create_chore(name,freq,'5','');qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                self.ui.reassign(qid,10,'assignment',self.ui.reassign_snapshot(qid));self.ui.timing.set_policy(qid,'skip')
            p.save_reminders(10,True,'09:00',p.settings(10));await p.send_due_reminders()
            text=self.dm.send.call_args.args[0];self.assertIn('Away Monday',text);self.assertNotIn('Home Monday',text);self.assertNotIn('Wednesday chore',text)
            self.dm.send.reset_mock()
        with self.clock('2026-10-21T09:00:00'):
            await p.send_due_reminders();text=self.dm.send.call_args.args[0];self.assertIn('Wednesday chore',text);self.assertNotIn('Away Monday',text)
            self.dm.send.reset_mock()
        with self.clock('2026-10-26T09:00:00'):
            await p.send_due_reminders();text=self.dm.send.call_args.args[0];self.assertIn('Home Monday',text);self.assertNotIn('Away Monday',text)

    async def test_audit10_changed_times_cancel_old_slot_and_new_slot_sends_once(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        async def fetch(uid):
            p.save_reminders(10,True,'09:01',p.settings(10));return self.dm
        with self.clock('2026-10-20T09:00:00'):
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
            self.dm.send.assert_not_awaited()
        with self.clock('2026-10-20T09:01:00'):
            await p.send_due_reminders();await p.send_due_reminders()
        self.dm.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT slot,status FROM reminder_deliveries ORDER BY slot').fetchall(),[('2026-10-20 09:00','canceled'),('2026-10-20 09:01','sent')])

    async def test_audit10_slow_first_recipient_cannot_send_late_second_reminder(self):
        p=self.ui.planning
        with self.clock('2026-10-20T09:14:59'):
            self.ui.reassign(1,20,'assignment',self.ui.reassign_snapshot(1))
            for uid in (10,20):p.save_reminders(uid,True,'09:00',p.settings(uid))
            async def fetch(uid):
                self.app.now_local.return_value=datetime(2026,10,20,9,15,1,tzinfo=self.app.QUEST_TIMEZONE)
                return self.dm
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch) as calls:await p.send_due_reminders()
        self.dm.send.assert_not_awaited();self.assertEqual(calls.await_count,1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM reminder_deliveries WHERE user_id='20'").fetchone(),(0,))

    async def test_audit10_concurrent_dispatch_with_transfer_delivers_only_to_new_owner(self):
        p=self.ui.planning;dms={uid:SimpleNamespace(send=AsyncMock()) for uid in (10,20)}
        started=asyncio.Event();release=asyncio.Event()
        async def fetch(uid):
            if uid==10:started.set();await release.wait()
            return dms[uid]
        with self.clock('2026-10-20T09:00:00'):
            for uid in (10,20):p.save_reminders(uid,True,'09:00',p.settings(uid))
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):
                task=asyncio.create_task(p.send_due_reminders())
                try:
                    await asyncio.wait_for(started.wait(),timeout=1)
                    self.ui.reassign(2,20,'assignment',self.ui.reassign_snapshot(2))
                    await p.send_due_reminders()
                finally:release.set();await task
        dms[10].send.assert_not_awaited();dms[20].send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT user_id,status FROM reminder_deliveries ORDER BY user_id').fetchall(),[('10','canceled'),('20','sent')])

    async def test_audit10_empty_slot_is_not_backfilled_after_new_claim(self):
        p=self.ui.planning
        with self.clock('2026-10-20T09:00:00'):
            self.ui.drop_chore(10,2,self.ui.snapshot(2))
            p.save_reminders(10,True,'09:00,09:01',p.settings(10))
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
            self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries').fetchone(),('skipped_empty',))
            self.ui.reassign(1,10,'occurrence',self.ui.reassign_snapshot(1))
        with self.clock('2026-10-20T09:01:00'):
            await p.send_due_reminders();await p.send_due_reminders()
        self.dm.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries ORDER BY slot').fetchall(),[('skipped_empty',),('sent',)])

    async def test_audit10_first_tick_after_handoff_does_not_send_previous_week_slot(self):
        p=self.ui.planning
        with self.clock('2026-10-25T18:00:00'):
            p.save_reminders(10,True,'17:59,18:00',p.settings(10))
            await p.send_due_reminders()
            self.dm.send.assert_awaited_once()
            self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries ORDER BY slot').fetchall(),[('skipped_week',),('sent',)])

    async def test_audit10_skip_statuses_are_explained_in_private_reminder_controls(self):
        p=self.ui.planning
        for status,text in (('skipped_empty','no due chores'),('skipped_away','away'),('skipped_week','previous household week'),('canceled','changed')):
            self.db.execute("INSERT OR REPLACE INTO reminder_deliveries VALUES('10','2026-10-20 09:00',?)",(status,));self.db.commit()
            self.assertIn(text,p.Reminders(10).embed.fields[0].value)

    async def test_audit10_reassignment_does_not_enable_recipient_reminders(self):
        p=self.ui.planning
        with self.clock('2026-10-20T09:00:00'):
            p.save_reminders(10,True,'09:00',p.settings(10))
            self.ui.reassign(2,20,'assignment',self.ui.reassign_snapshot(2))
            before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','users','claims','week_signups','completion_log')}
            await p.send_due_reminders()
            self.dm.send.assert_not_awaited();self.assertEqual(p.settings(20)[0],0)
            self.assertEqual(before,{t:self.db.execute('SELECT * FROM '+t).fetchall() for t in before})

    async def test_audit10_moved_skip_occurrence_waits_for_chosen_day(self):
        p=self.ui.planning;w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            p.save_reminders(10,True,'09:00',p.settings(10))
            self.ui.timing.set_policy(2,'skip')
            modal=w.MoveModal(10,2,self.ui.snapshot(2),lambda:w.Card(10,2))
            modal.day._value='2026-10-21';event=Interaction();await modal.on_submit(event)
            confirm=next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm')
            await confirm.callback(event)
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
        with self.clock('2026-10-21T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
            self.assertIn('My bathroom',self.dm.send.call_args.args[0]);self.dm.send.reset_mock()
        with self.clock('2026-10-22T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
            self.assertFalse(self.ui.ready(2))
            self.assertTrue(self.ui.timing.state(2)[0].startswith('2026-10-25T18:00:00'))
        with self.clock('2026-10-26T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_audit10_moved_monthly_skip_waits_until_next_month_and_survives_reload(self):
        from chore_timing import ChoreTiming
        p=self.ui.planning;w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            self.ui.update_chore(2,'My bathroom','monthly','10','',self.ui.snapshot(2))
            self.ui.timing.set_policy(2,'skip')
            p.save_reminders(10,True,'09:00',p.settings(10))
            modal=w.MoveModal(10,2,self.ui.snapshot(2),lambda:w.Card(10,2));modal.day._value='2026-10-21'
            event=Interaction();await modal.on_submit(event)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
        with self.clock('2026-10-22T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
            self.assertFalse(self.ui.ready(2))
            self.assertFalse(ChoreTiming(vars(self.app),self.db).ready(2))
            self.ui.timing.set_policy(2,'keep');self.ui.timing.set_policy(2,'skip')
            self.assertTrue(self.ui.timing.policy_state(2)[1].startswith('2026-12-01T00:00:00'))
        with self.clock('2026-11-01T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
            self.assertIn('My bathroom',self.dm.send.call_args.args[0])

    async def test_audit10_delayed_skip_check_does_not_skip_current_regular_week(self):
        p=self.ui.planning;w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            self.ui.timing.set_policy(2,'skip');p.save_reminders(10,True,'09:00',p.settings(10))
            modal=w.MoveModal(10,2,self.ui.snapshot(2),lambda:w.Card(10,2));modal.day._value='2026-10-21'
            event=Interaction();await modal.on_submit(event)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
        with self.clock('2026-10-26T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
            self.assertTrue(self.ui.ready(2));self.assertIn('My bathroom',self.dm.send.call_args.args[0])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_audit10_rename_during_recipient_lookup_uses_current_name(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        async def fetch(uid):
            self.ui.update_chore(2,'Renamed bathroom','weekly','10','',self.ui.snapshot(2))
            return self.dm
        with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):
            with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        self.assertIn('Renamed bathroom',self.dm.send.call_args.args[0])
        self.assertNotIn('My bathroom',self.dm.send.call_args.args[0])

    async def test_audit10_new_assignment_during_lookup_is_included(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        async def fetch(uid):
            self.ui.reassign(1,10,'occurrence',self.ui.reassign_snapshot(1))
            return self.dm
        with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):
            with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        text=self.dm.send.call_args.args[0]
        self.assertIn('Fill dishwasher',text);self.assertIn('My bathroom',text)

    async def test_audit10_skip_deadline_crossed_during_lookup_does_not_send_old_work(self):
        p=self.ui.planning;p.save_reminders(10,True,'23:59',p.settings(10))
        with self.clock('2026-10-19T23:59:59'):
            self.db.execute("UPDATE quests SET completed=1,reset_after=NULL");self.db.commit()
            self.ui.create_chore('Monday skip','monday','5','')
            qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
            self.ui.reassign(qid,10,'assignment',self.ui.reassign_snapshot(qid));self.ui.timing.set_policy(qid,'skip')
            later=datetime(2026,10,20,0,0,1,tzinfo=self.app.QUEST_TIMEZONE)
            async def fetch(uid):
                self.app.now_local.return_value=later
                return self.dm
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries').fetchone(),('canceled',))

    async def test_audit10_slot_expiring_during_lookup_is_not_sent_late(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        with self.clock('2026-10-20T09:14:59'):
            async def fetch(uid):
                self.app.now_local.return_value=datetime(2026,10,20,9,15,1,tzinfo=self.app.QUEST_TIMEZONE)
                return self.dm
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries').fetchone(),('canceled',))

    async def test_audit10_noon_reset_during_lookup_includes_new_due_slot(self):
        p=self.ui.planning;p.save_reminders(10,True,'11:59',p.settings(10))
        with self.clock('2026-10-20T11:59:59'):
            self.db.execute("UPDATE quests SET frequency='twice-daily',assigned_to='10',completed=1,last_completed='2026-10-20T10:00:00-04:00',reset_after='2026-10-20T12:00:00-04:00' WHERE id=1");self.db.commit()
            async def fetch(uid):
                self.app.now_local.return_value=datetime(2026,10,20,12,0,1,tzinfo=self.app.QUEST_TIMEZONE)
                return self.dm
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):await p.send_due_reminders()
        self.assertIn('Fill dishwasher',self.dm.send.call_args.args[0])

    async def test_audit10_household_channel_changed_during_lookup_cancels(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        async def fetch(uid):
            self.db.execute("UPDATE chore_board SET channel_id='999'");self.db.commit()
            return self.dm
        with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):
            with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()

    async def test_audit9_competing_card_claims_in_both_orders(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for first,second in ((10,20),(20,10)):
                self.ui.create_chore(f'Claim race {first}','one-time','5','')
                qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                views=[w.Card(uid,qid) for uid in (first,second)]
                menus=[w.ClaimChoices(uid,qid) for uid in (first,second)]
                actions=[(next(c for c in v.children if getattr(c,'label',None)=='Just this occurrence').callback,Interaction(uid)) for v,uid in zip(menus,(first,second))]
                await self.audit9_queue(*actions)
                self.assertEqual(self.ui.owned_scope(qid),(str(first),'occurrence'))
                self.assertIn('changed',actions[1][1].response.payload['content'])
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM claims WHERE quest_id=?',(qid,)).fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_audit9_competing_week_reservations_current_and_next(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for offset,label in ((0,'Take this week'),(1,'Take next week')):
                for first,second in ((10,20),(20,10)):
                    self.ui.create_chore(f'Week race {offset} {first}','daily','5','')
                    qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                    actions=[(next(c for c in w.Card(uid,qid).children if getattr(c,'label',None)==label).callback,Interaction(uid)) for uid in (first,second)]
                    await self.audit9_queue(*actions)
                    self.assertEqual(self.ui.weekly_owner(qid,offset),str(first))
                    self.assertIn('changed',actions[1][1].response.payload['embed'].description)

    async def test_audit9_card_and_inline_done_together_award_once(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            card=w.Card(10,2);panel=w.render(w.Browse(10))
            inline=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Button) and c.label=='Done')
            actions=[(next(c for c in card.children if getattr(c,'label',None)=='Done').callback,Interaction()),(inline.callback,Interaction())]
            await self.audit9_queue(*actions)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(10,1))
            self.assertEqual(self.db.execute('SELECT quest_id,user_id,points FROM completion_log').fetchall(),[(2,'10',10)])
            self.dm.send.assert_not_called()

    async def test_audit9_two_different_completions_keep_both_awards_and_one_streak_day(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=1");self.db.commit()
            actions=[(next(c for c in w.Card(10,qid).children if getattr(c,'label',None)=='Done').callback,Interaction()) for qid in (1,2)]
            await self.audit9_queue(*actions)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(15,1))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(2,))

    async def test_audit9_done_and_drop_both_orders(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for done_first in (True,False):
                self.ui.create_chore('Drop race '+str(done_first),'weekly','5','')
                qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=?",(qid,));self.db.commit()
                done=(next(c for c in w.Card(10,qid).children if getattr(c,'label',None)=='Done').callback,Interaction())
                drop=(next(c for c in self.ui.DropChoreView(10,qid,self.ui.snapshot(qid)).children if getattr(c,'label',None)=='Drop ongoing assignment').callback,Interaction())
                await self.audit9_queue(*( (done,drop) if done_first else (drop,done) ))
                self.assertEqual(self.db.execute('SELECT completed,assigned_to FROM quests WHERE id=?',(qid,)).fetchone(),(1,'10') if done_first else (0,None))
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log WHERE quest_id=?',(qid,)).fetchone(),(int(done_first),))

    async def test_audit9_done_and_reassign_both_orders_preserve_earned_points(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for scope in ('occurrence','week0','assignment'):
                for done_first in (True,False):
                    self.ui.create_chore(f'Reassign race {scope} {done_first}','daily','5','')
                    qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                    self.ui.reassign(qid,10,scope,self.ui.reassign_snapshot(qid))
                    done=(next(c for c in w.Card(10,qid).children if getattr(c,'label',None)=='Done').callback,Interaction())
                    view=self.ui.ReassignView(10,qid=qid,scope=scope,expected=self.ui.reassign_snapshot(qid))
                    view.target=SimpleNamespace(id=20,bot=False,guild=SimpleNamespace(id=1))
                    give=(view.confirm,Interaction())
                    await self.audit9_queue(*( (done,give) if done_first else (give,done) ))
                    self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=?',(qid,)).fetchone(),(int(done_first),))
                    self.assertEqual(self.db.execute('SELECT user_id,points FROM completion_log WHERE quest_id=?',(qid,)).fetchall(),[('10',5)] if done_first else [])
                    if not done_first:self.assertEqual(w.ownership(qid)[0],'20')
                    else:self.assertIn('changed',give[1].result['content'])

    async def test_audit9_done_and_trade_acceptance_both_orders(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for done_first in (True,False):
                ids=[]
                for uid in (10,20):
                    self.ui.create_chore(f'Trade race {done_first} {uid}','daily','5','')
                    qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0];ids.append(qid)
                    self.ui.reassign(qid,uid,'occurrence',self.ui.reassign_snapshot(qid))
                offered,requested=ids
                self.ui.propose_trade(10,offered,requested,self.ui.trade_snapshot(offered),self.ui.trade_snapshot(requested))
                tid=self.db.execute('SELECT MAX(id) FROM chore_trades').fetchone()[0]
                inbox=self.ui.TradeInboxView(20,selected=tid)
                accept=(next(c for c in inbox.children if getattr(c,'label',None)=='Accept trade').callback,Interaction(20))
                done=(next(c for c in w.Card(10,offered).children if getattr(c,'label',None)=='Done').callback,Interaction())
                await self.audit9_queue(*( (done,accept) if done_first else (accept,done) ))
                self.assertEqual(self.db.execute('SELECT status FROM chore_trades WHERE id=?',(tid,)).fetchone(),('expired',) if done_first else ('accepted',))
                self.assertEqual(self.db.execute('SELECT user_id FROM completion_log WHERE quest_id=?',(offered,)).fetchall(),[('10',)] if done_first else [])
                self.assertEqual(self.ui.owned_scope(requested)[0],'20' if done_first else '10')

    async def test_audit9_done_and_schedule_change_both_orders(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for done_first in (True,False):
                self.ui.create_chore('Schedule race '+str(done_first),'weekly','5','')
                qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=?",(qid,));self.db.commit()
                done=(next(c for c in w.Card(10,qid).children if getattr(c,'label',None)=='Done').callback,Interaction())
                day=self.ui.ChooseDayView(10,qid,self.ui.snapshot(qid),day='wednesday')
                change=(next(c for c in day.children if getattr(c,'label',None)=='Save day').callback,Interaction())
                await self.audit9_queue(*( (done,change) if done_first else (change,done) ))
                self.assertEqual(self.db.execute('SELECT completed,frequency FROM quests WHERE id=?',(qid,)).fetchone(),(1,'weekly') if done_first else (0,'wednesday'))
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log WHERE quest_id=?',(qid,)).fetchone(),(int(done_first),))

    async def test_audit9_completion_failure_rolls_back_points_history_and_revision(self):
        import sqlite3
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',30,2)")
            self.db.execute("CREATE TRIGGER audit9_abort BEFORE INSERT ON completion_log BEGIN SELECT RAISE(ABORT,'audit failure'); END");self.db.commit()
            before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','users','claims','chore_timing','chore_revisions','completion_log')}
            with self.assertRaises(sqlite3.IntegrityError):await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
            self.assertEqual(before,{t:self.db.execute('SELECT * FROM '+t).fetchall() for t in before})

    async def test_audit9_restart_keeps_unchanged_pending_trade_valid(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            before=self.db.execute('SELECT * FROM chore_revisions ORDER BY quest_id').fetchall()
            path=Path(self.app.__file__)
            spec=importlib.util.spec_from_file_location('sprig_audit9_restarted',path)
            restarted=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(restarted)
            try:
                with patch.object(restarted,'now_local',return_value=self.app.now_local()):
                    self.assertEqual(before,restarted.db.execute('SELECT * FROM chore_revisions ORDER BY quest_id').fetchall())
                    self.assertIn('accepted',restarted.chore_ui.respond_trade(20,1,'accept'))
                    self.assertEqual(restarted.chore_ui.owned_scope(1)[0],'20')
                    self.assertEqual(restarted.chore_ui.owned_scope(other)[0],'10')
            finally:
                await restarted.bot.close();restarted.db.close()

    async def test_audit9_revision_persists_and_ignores_noop_updates(self):
        import sqlite3
        from contextlib import closing
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2");self.db.commit()
            revision=self.db.execute('SELECT revision FROM chore_revisions WHERE quest_id=2').fetchone()
            self.db.execute('UPDATE quests SET frequency=LOWER(TRIM(frequency)),assigned_to=assigned_to WHERE id=2');self.db.commit()
            self.assertEqual(revision,self.db.execute('SELECT revision FROM chore_revisions WHERE quest_id=2').fetchone())
            path=self.db.execute('PRAGMA database_list').fetchone()[2]
            with closing(sqlite3.connect(path)) as second:
                self.assertEqual(revision,second.execute('SELECT revision FROM chore_revisions WHERE quest_id=2').fetchone())

    async def test_audit9_lost_completion_reply_retry_does_not_award_again(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            view=w.Card(10,2)
            done=next(c for c in view.children if getattr(c,'label',None)=='Done')
            failed=Interaction();failed.response.edit_message=AsyncMock(side_effect=ConnectionError('reply unavailable'))
            with self.assertRaises(ConnectionError):await done.callback(failed)
            retry=Interaction();await done.callback(retry)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(10,1))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertIn('changed',retry.response.payload['embed'].description)

    async def test_audit9_trade_accept_and_cancel_compete_without_partial_swap(self):
        with self.clock('2026-10-20T10:00:00'):
            for accept_first in (True,False):
                ids=[]
                for uid in (10,20):
                    self.ui.create_chore(f'Cancel trade {accept_first} {uid}','daily','5','')
                    qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0];ids.append(qid)
                    self.ui.reassign(qid,uid,'occurrence',self.ui.reassign_snapshot(qid))
                offered,requested=ids
                self.ui.propose_trade(10,offered,requested,self.ui.trade_snapshot(offered),self.ui.trade_snapshot(requested))
                tid=self.db.execute('SELECT MAX(id) FROM chore_trades').fetchone()[0]
                accept=(next(c for c in self.ui.TradeInboxView(20,selected=tid).children if getattr(c,'label',None)=='Accept trade').callback,Interaction(20))
                cancel=(next(c for c in self.ui.TradeInboxView(10,selected=tid).children if getattr(c,'label',None)=='Cancel proposal').callback,Interaction())
                await self.audit9_queue(*( (accept,cancel) if accept_first else (cancel,accept) ))
                self.assertEqual(self.db.execute('SELECT status FROM chore_trades WHERE id=?',(tid,)).fetchone(),('accepted',) if accept_first else ('canceled',))
                self.assertEqual([self.ui.owned_scope(qid)[0] for qid in ids],['20','10'] if accept_first else ['10','20'])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_audit9_trade_rollback_preserves_revision_and_can_retry_freshly(self):
        import sqlite3
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            before=self.db.execute('SELECT * FROM chore_revisions ORDER BY quest_id').fetchall()
            self.db.execute(f"CREATE TRIGGER audit9_swap_abort BEFORE UPDATE ON claims WHEN NEW.quest_id={other} BEGIN SELECT RAISE(ABORT,'swap failure'); END");self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):self.ui.respond_trade(20,1,'accept')
            self.assertEqual(before,self.db.execute('SELECT * FROM chore_revisions ORDER BY quest_id').fetchall())
            self.assertEqual(self.ui.owned_scope(1)[0],'10');self.assertEqual(self.ui.owned_scope(other)[0],'20')
            self.db.execute('DROP TRIGGER audit9_swap_abort');self.db.commit()
            self.assertIn('accepted',self.ui.respond_trade(20,1,'accept'))

    async def test_audit9_stale_done_after_undo_does_not_recomplete(self):
        with self.clock('2026-10-20T10:00:00'):
            old=self.ui.PersonalView(10,'mine',selected=2)
            await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
            event_id=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
            self.assertIn('undone',self.ui.undo_completion(10,event_id))
            event=Interaction();await old.act(event,'done')
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertIn('changed',event.response.payload['embed'].description)

    async def test_audit9_trade_expires_when_ownership_changes_away_and_back(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.ui.reassign(1,30,'occurrence',self.ui.reassign_snapshot(1))
            self.ui.reassign(1,10,'occurrence',self.ui.reassign_snapshot(1))
            text=self.ui.respond_trade(20,1,'accept')
            self.assertIn('expired',text)
            self.assertEqual(self.ui.owned_scope(1),('10','occurrence'))
            self.assertEqual(self.ui.owned_scope(other),('20','occurrence'))

    async def test_audit9_old_week_release_cannot_remove_fresh_signup(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            old=self.ui.WeeklyView(10,selected=1)
            await old.act(Interaction(),True)
            self.ui.signup(10,1,self.ui.week_key())
            event=Interaction();await old.act(event,True)
            self.assertEqual(self.ui.weekly_owner(1),'10')
            self.assertIn('changed',event.result['embed'].description)

    async def test_audit9_stale_completion_after_schedule_edit_and_revert(self):
        with self.clock('2026-10-20T10:00:00'):
            old=self.ui.PersonalView(10,'mine',selected=2)
            self.ui.update_chore(2,'My bathroom','tuesday','10','',self.ui.snapshot(2))
            self.ui.update_chore(2,'My bathroom','weekly','10','',self.ui.snapshot(2))
            await old.act(Interaction(),'done')
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))

    async def test_attention_combines_reasons_once_and_preserves_household_data(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-19T09:00:00'):
            self.ui.create_chore('Monday blocked','monday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Monday blocked'").fetchone()[0]
            self.db.execute('UPDATE quests SET assigned_to=? WHERE id=?',('10',qid));self.db.commit()
            self.assertIn('saved',p.report_help(10,qid,'Need supplies','No cleaner',p.help_snapshot(qid)))
        with self.clock('2026-10-20T09:00:00'):
            self.db.execute('UPDATE quests SET assigned_to=NULL WHERE id=?',(qid,));self.db.commit()
            before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','users','claims','completion_log','chore_help')}
            view=w.Attention(10,Interaction().guild)
            rows=[r for r in view.entries if r[0][0]==qid]
            self.assertEqual(len(rows),1);self.assertEqual(rows[0][1:3],(True,True));self.assertEqual(rows[0][3][4],'Need supplies')
            field=next(f for f in view.embed.fields if f.name=='Monday blocked')
            for text in ('Overdue','Needs someone','Blocked','No cleaner'):self.assertIn(text,field.value)
            self.assertEqual(before,{t:self.db.execute('SELECT * FROM '+t).fetchall() for t in before})

    async def test_attention_today_future_completed_archived_and_no_deadline(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            for name,freq in [('Today','tuesday'),('Future','wednesday'),('One time','one-time'),('Archived','daily')]:self.ui.create_chore(name,freq,'5','')
            ids=dict(self.db.execute('SELECT name,id FROM quests'))
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE name='Today'")
            self.db.execute("INSERT INTO archived_chores VALUES(?,'10','now')",(ids['Archived'],))
            self.db.execute('UPDATE quests SET completed=1 WHERE id=2');self.db.commit()
            rows={r[0][1]:r for r in w.Attention(10).entries}
            self.assertNotIn('Today',rows);self.assertNotIn('Future',rows);self.assertNotIn('Archived',rows);self.assertNotIn('My bathroom',rows)
            self.assertEqual(rows['One time'][1:3],(False,True));self.assertIsNone(rows['One time'][4])

    async def test_attention_am_boundary_and_moved_occurrence_day_end(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            self.ui.create_chore('Morning shift','daily-am','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Morning shift'").fetchone()[0]
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=?",(qid,));self.db.commit()
            self.assertNotIn(qid,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-20T12:00:00'):
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==qid)[1])
            self.db.execute("INSERT INTO occurrence_moves VALUES(?,'2026-10-21')",(qid,));self.db.commit()
            self.assertNotIn(qid,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-21T23:59:59'):
            self.assertNotIn(qid,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-22T00:00:00'):
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==qid)[1])

    async def test_attention_flexible_deadline_persists_and_checklist_edit_does_not_erase_overdue(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-20T09:00:00'):
            w.Attention(10)
            self.assertNotIn(2,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-25T17:59:59'):
            self.assertNotIn(2,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-25T18:00:00'):
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==2)[1])
            p.save_plan(2,'10','Wipe sink',p.plan(2))
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==2)[1])
            saved=self.db.execute('SELECT * FROM attention_windows WHERE quest_id=2').fetchone()
            w.recovery.live.clear();w.Attention(10)
            self.assertEqual(saved,self.db.execute('SELECT * FROM attention_windows WHERE quest_id=2').fetchone())

    async def test_attention_skip_missed_resolved_help_and_next_week_signup(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-19T09:00:00'):
            self.ui.create_chore('Skip Monday','monday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Skip Monday'").fetchone()[0]
            self.ui.timing.set_policy(qid,'skip')
            self.ui.signup(10,1,self.ui.week_key(1))
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==1)[2])
            self.assertIn('saved',p.report_help(10,2,'Need help','Heavy',p.help_snapshot(2)))
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==2)[3])
            p.resolve_help(20,2,p.help_snapshot(2))
            self.assertNotIn(2,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-20T09:00:00'):
            self.assertNotIn(qid,[r[0][0] for r in w.Attention(10).entries])

    async def test_attention_dashboard_navigation_paging_card_back_and_recovery(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            for n in range(11):self.ui.create_chore(f'Attention {n:02d}','one-time','5','')
            event=Interaction()
            await next(c for c in w.Dashboard(10).children if c.label=='Needs attention').callback(event)
            view=event.response.payload['view'];self.assertIsInstance(view,w.Chores)
            self.assertEqual(view.state['who'],'attention')
            panel=w.render(view)
            await self.activate(panel,'Next >',event)
            panel=self.rendered(event);view=panel.source;self.assertEqual(view.page,1)
            picker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select));picker._values=[picker.options[0].value]
            await picker.callback(event);card=self.rendered(event)
            await self.activate(card,'Back',event)
            self.assertEqual(self.rendered(event).source.page,1)
            panel=w.render(w.Attention(10,page=1));token=panel.recovery_token;w.recovery.live.clear()
            await w.recovery.route(event,token,'r')
            self.assertIsInstance(event.response.payload['view'],w.Attention);self.assertEqual(event.response.payload['view'].page,1)
            self.assertFalse(await view.interaction_check(Interaction(20)))
            self.assert_screen_limits(w.Dashboard(301104023405199361));self.assert_screen_limits(view)
            self.assertTrue(panel.has_components_v2())


    async def test_attention_monthly_and_daily_boundaries_with_fall_dst(self):
        w=self.ui.workspace
        with self.clock('2026-10-31T09:00:00'):
            self.ui.create_chore('Monthly check','monthly','5','')
            self.db.execute("UPDATE quests SET assigned_to='10'");self.db.commit()
            self.assertEqual(w.Attention(10).entries,[])
        with self.clock('2026-11-01T00:00:00'):
            rows={r[0][1]:r for r in w.Attention(10).entries}
            self.assertTrue(rows['Monthly check'][1]);self.assertTrue(rows['Fill dishwasher'][1])
            self.assertEqual(rows['Monthly check'][4].hour,0)
        with self.clock('2026-11-01T03:00:00'):
            rows={r[0][1]:r for r in w.Attention(10).entries}
            self.assertTrue(rows['Monthly check'][1]);self.assertTrue(rows['Fill dishwasher'][1])

    async def test_attention_completed_occurrence_gets_new_flexible_window(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=1");self.db.commit()
            w.Attention(10)
        with self.clock('2026-10-21T09:00:00'):
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==1)[1])
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            self.assertNotIn(1,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-22T09:00:00'):
            self.assertNotIn(1,[r[0][0] for r in w.Attention(10).entries])
        with self.clock('2026-10-23T00:00:00'):
            self.assertTrue(next(r for r in w.Attention(10).entries if r[0][0]==1)[1])

    async def test_attention_empty_and_shorter_page_clamps(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T09:00:00'):
            self.db.execute("UPDATE quests SET completed=1");self.db.commit()
            view=w.Attention(10,page=99)
            self.assertEqual(view.entries,[]);self.assertEqual(view.page,0)
            self.assertIn('Nothing needs attention',[f.name for f in view.embed.fields])
            self.assertIn('Page 1 of 1',view.embed.footer.text)

    async def test_points_reset_owner_only_button_and_forged_confirmation(self):
        w=self.ui.workspace;owner=301104023405199361
        self.assertNotIn('Reset points',[getattr(c,'label',None) for c in w.Points(10).children])
        self.assertIn('Reset points',[getattr(c,'label',None) for c in w.Points(owner).children])
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',25,3)");self.db.commit()
        view=w.ResetPoints(owner,target='10',confirm=True)
        await view.apply(Interaction(20))
        await w.ResetPoints(10,target='10',confirm=True).apply(Interaction(10))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(25,))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points_reset_log').fetchone(),(0,))

    async def test_points_reset_one_keeps_streak_history_and_other_accounts(self):
        w=self.ui.workspace;owner=301104023405199361
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('20',40,8)");self.db.commit()
        before=self.db.execute("SELECT streak,last_completed FROM users WHERE id='10'").fetchone()
        history=self.db.execute('SELECT * FROM completion_log').fetchall()
        quests=self.db.execute('SELECT * FROM quests').fetchall()
        view=w.ResetPoints(owner,target='10',confirm=True)
        self.assertIn('keep unchanged',view.embed.description)
        await view.apply(Interaction(owner))
        self.assertEqual(self.db.execute("SELECT points,streak,last_completed FROM users WHERE id='10'").fetchone(),(0,*before))
        self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='20'").fetchone(),(40,8))
        self.assertEqual(self.db.execute('SELECT * FROM completion_log').fetchall(),history)
        self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),quests)
        self.assertEqual(self.db.execute('SELECT actor,user_id FROM points_reset_log').fetchall(),[(str(owner),'10')])

    async def test_points_reset_everyone_optional_streaks_and_duplicate_click(self):
        owner=301104023405199361;w=self.ui.workspace
        self.db.executemany('INSERT INTO users(id,points,streak,last_completed) VALUES(?,?,?,?)',[('10',25,3,'2026-10-20'),('20',40,8,'2026-10-19')]);self.db.commit()
        view=w.ResetPoints(owner,reset_streaks=True,confirm=True)
        self.assertIn('2 account(s), 65 points',view.embed.description)
        self.assertIn('reset to zero',view.embed.description)
        await asyncio.gather(view.apply(Interaction(owner)),view.apply(Interaction(owner)))
        self.assertEqual(self.db.execute('SELECT points,streak,last_completed FROM users').fetchall(),[(0,0,None),(0,0,None)])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points_reset_log').fetchone(),(2,))

    async def test_points_reset_stale_confirmation_and_cancel_are_read_only(self):
        w=self.ui.workspace;owner=301104023405199361
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',25,3)");self.db.commit()
        view=w.ResetPoints(owner,confirm=True)
        cancel=next(c for c in view.children if getattr(c,'label',None)=='Cancel')
        await cancel.callback(Interaction(owner))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(25,))
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('20',5,1)");self.db.commit()
        await view.apply(Interaction(owner))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points_reset_log').fetchone(),(0,))
        self.assertEqual(self.db.execute('SELECT SUM(points) FROM users').fetchone(),(30,))

    async def test_points_reset_atomic_rollback_and_epoch_blocks_old_undo(self):
        owner=301104023405199361;w=self.ui.workspace
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        event=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
        self.db.execute("CREATE TRIGGER fail_reset BEFORE INSERT ON points_reset_log BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        with self.assertRaises(Exception):await w.ResetPoints(owner,target='10',confirm=True).apply(Interaction(owner))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
        self.db.execute('DROP TRIGGER fail_reset');self.db.commit()
        await w.ResetPoints(owner,target='10',confirm=True).apply(Interaction(owner))
        self.db.execute("UPDATE users SET points=10 WHERE id='10'");self.db.commit()
        result=self.ui.undo_completion(10,event)
        self.assertIn('cannot safely',result)
        self.assertEqual(self.db.execute('SELECT undone_at FROM completion_log WHERE id=?',(event,)).fetchone(),(None,))

    async def test_points_reset_selector_and_v2_confirmation_limits(self):
        owner=301104023405199361;w=self.ui.workspace
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',25,3)");self.db.commit()
        view=w.ResetPoints(owner)
        picker=next(c for c in view.children if isinstance(c,discord.ui.UserSelect))
        picker._values=[SimpleNamespace(id=10,bot=False)]
        interaction=Interaction(owner)
        await picker.callback(interaction)
        confirm=interaction.response.payload['view']
        self.assertEqual(confirm.target,'10')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points_reset_log').fetchone(),(0,))
        self.assert_screen_limits(confirm)
        self.assertTrue(w.render(confirm).to_components())


    def reset_batch(self):
        return self.db.execute('SELECT id,actor,details,created_at,undone_at FROM points_reset_batches ORDER BY id DESC LIMIT 1').fetchone()

    async def test_owner_recovery_reset_undo_preserves_or_restores_streaks(self):
        owner=301104023405199361;w=self.ui.workspace
        for reset_streaks in (False,True):
            self.db.execute("INSERT OR REPLACE INTO users(id,points,streak,last_completed) VALUES('10',35,4,'2026-10-20')");self.db.commit()
            await w.ResetPoints(owner,target='10',reset_streaks=reset_streaks,confirm=True).apply(Interaction(owner))
            batch=self.reset_batch()
            self.assertIn('undone',w.undo_points_reset(owner,batch[0],batch))
            self.assertEqual(self.db.execute("SELECT points,streak,last_completed FROM users WHERE id='10'").fetchone(),(35,4,'2026-10-20'))
            self.assertIsNotNone(self.reset_batch()[4])
            self.assertIn('already undone',w.undo_points_reset(owner,batch[0],batch))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM owner_action_log WHERE action='undo_points_reset'").fetchone(),(2,))

    async def test_owner_recovery_reset_undo_everyone_is_atomic_and_rejects_new_activity(self):
        owner=301104023405199361;w=self.ui.workspace
        self.db.executemany('INSERT INTO users(id,points,streak) VALUES(?,?,?)',[('10',15,2),('20',20,3)]);self.db.commit()
        await w.ResetPoints(owner,confirm=True).apply(Interaction(owner))
        batch=self.reset_batch()
        self.db.execute("UPDATE users SET points=5 WHERE id='20'");self.db.commit()
        self.assertIn('Nothing restored',w.undo_points_reset(owner,batch[0],batch))
        self.assertEqual(self.db.execute('SELECT points FROM users ORDER BY id').fetchall(),[(0,),(5,)])
        self.db.execute("UPDATE users SET points=0 WHERE id='20'");self.db.commit()
        self.db.execute("CREATE TRIGGER fail_recovery BEFORE INSERT ON owner_action_log BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        with self.assertRaises(Exception):w.undo_points_reset(owner,batch[0],batch)
        self.assertEqual(self.db.execute('SELECT points FROM users ORDER BY id').fetchall(),[(0,),(0,)])
        self.assertIsNone(self.reset_batch()[4])
        self.db.execute('DROP TRIGGER fail_recovery');self.db.commit()
        self.assertIn('undone',w.undo_points_reset(owner,batch[0],batch))
        self.assertEqual(self.db.execute('SELECT points FROM users ORDER BY id').fetchall(),[(15,),(20,)])

    async def test_owner_recovery_reset_undo_checks_completion_watermark_and_later_resets(self):
        owner=301104023405199361;w=self.ui.workspace
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',10,2)");self.db.commit()
        await w.ResetPoints(owner,target='10',confirm=True).apply(Interaction(owner))
        batch=self.reset_batch()
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        self.db.execute("UPDATE users SET points=0,streak=2,last_completed=NULL WHERE id='10'");self.db.commit()
        self.assertIn('Nothing restored',w.undo_points_reset(owner,batch[0],batch))
        await w.ResetPoints(owner,target='10',confirm=True).apply(Interaction(owner))
        self.assertIn('Nothing restored',w.undo_points_reset(owner,batch[0],batch))

    async def test_owner_recovery_reset_undo_private_confirmation_permissions_and_cancel(self):
        owner=301104023405199361;w=self.ui.workspace
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',10,2)");self.db.commit()
        await w.ResetPoints(owner,target='10',confirm=True).apply(Interaction(owner))
        batch=self.reset_batch()
        self.assertIn('Only ginaria',w.undo_points_reset(10,batch[0],batch))
        self.assertNotIn('Reset history / Undo',[getattr(c,'label',None) for c in w.Points(10).children])
        history=w.ResetHistory(owner)
        self.assertFalse(await history.interaction_check(Interaction(10)))
        button=next(c for c in history.children if getattr(c,'label',None)=='Undo points reset')
        bad=Interaction(10);await button.callback(bad)
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(0,))
        good=Interaction(owner);await button.callback(good)
        confirmation=good.response.payload['view']
        self.assertIn('Undo this points reset',confirmation.embed.title)
        cancel=next(c for c in confirmation.children if getattr(c,'label',None)=='Cancel')
        await cancel.callback(Interaction(owner))
        self.assertIsNone(self.reset_batch()[4])
        confirm=next(c for c in confirmation.children if getattr(c,'label',None)=='Confirm')
        await asyncio.gather(confirm.callback(Interaction(owner)),confirm.callback(Interaction(owner)))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM owner_action_log WHERE action='undo_points_reset'").fetchone(),(1,))

    async def test_owner_recovery_completion_correction_preserves_audit_and_original_user(self):
        owner=301104023405199361
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        event=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
        self.assertIn('Only ginaria',self.ui.owner_undo_completion(20,event))
        self.assertIn('restored',self.ui.owner_undo_completion(owner,event))
        self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(0,0))
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
        self.assertIsNotNone(self.db.execute('SELECT undone_at FROM completion_log').fetchone()[0])
        self.assertEqual(self.db.execute('SELECT actor,action,target FROM owner_action_log').fetchall(),[(str(owner),'correct_completion',str(event))])
        self.assertIn('no longer available',self.ui.owner_undo_completion(owner,event))

    async def test_owner_can_mark_responsible_person_done_with_credit_audit_and_undo(self):
        owner=301104023405199361;w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            ordinary=w.Card(20,2,lambda:w.Dashboard(20),Interaction().guild)
            self.assertFalse(any(str(getattr(c,'label','')).startswith('Done for ') for c in ordinary.children))
            card=w.Card(owner,2,lambda:w.Dashboard(owner),Interaction().guild)
            proxy=next(c for c in card.children if str(getattr(c,'label','')).startswith('Done for '))
            self.assertEqual(proxy.style,discord.ButtonStyle.success)
            request=Interaction(owner);await proxy.callback(request)
            confirmation=request.response.payload['view']
            self.assertEqual(confirmation.embed.title,'Mark done for Person 10?')
            self.assertIn('10 points and streak credit',confirmation.embed.description)
            confirm=next(c for c in confirmation.children if getattr(c,'label',None)=='Confirm')
            denied=Interaction(20);await confirm.callback(denied)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            completed=Interaction(owner);await confirm.callback(completed)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(10,1))
            self.assertEqual(self.db.execute('SELECT user_id,actor_id FROM completion_log').fetchall(),[('10',str(owner))])
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(1,))
            panel=w.render(w.Card(owner,2,lambda:w.Dashboard(owner),Interaction().guild))
            undo=next(c for c in panel.walk_children() if str(getattr(c,'label','')).startswith('↶ Undo'))
            undone=Interaction(owner);await undo.callback(undone)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(0,0))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT actor,action FROM owner_action_log').fetchall(),[(str(owner),'correct_completion')])

    async def test_proxy_checklist_rendered_steps_credit_and_away_status(self):
        owner=301104023405199361
        w,p=self.ui.workspace,self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            p.save_plan(2,'','First step\nSecond step',p.plan(2))
            self.assertFalse(hasattr(p.Checklist(20,2),'step_buttons'))
            await self.activate(w.render(p.Checklist(10,2)),'First step',Interaction(10))
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away','Out')
            def card():
                return w.render(w.Card(owner,2,guild=Interaction(owner).guild))
            opened=Interaction(owner)
            await self.activate(card(),'Done for Person 10',opened)
            panel=self.rendered(opened)
            await self.activate(panel,'Second step',Interaction(20))
            self.assertEqual(p.checked(2),{0})
            checked=Interaction(owner)
            await self.activate(panel,'Second step',checked)
            self.assertEqual(dict(self.db.execute('SELECT item,checked_by FROM checklist_checks WHERE quest_id=2')),{0:'10',1:str(owner)})
            request=Interaction(owner)
            await self.activate(self.rendered(checked),'Done for Person 10',request)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            await self.activate(self.rendered(request),'Cancel',Interaction(owner))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            retry=Interaction(owner)
            await self.activate(card(),'Done for Person 10',retry)
            await self.activate(self.rendered(retry),'Confirm',Interaction(owner))
            self.assertEqual(self.db.execute('SELECT user_id,actor_id FROM completion_log').fetchall(),[('10',str(owner))])
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(10,1))
            self.assertFalse(hasattr(p.Checklist(owner,2),'step_buttons'))

    async def test_proxy_checklist_direct_access_rejects_reassignment(self):
        owner=301104023405199361
        w,p=self.ui.workspace,self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            p.save_plan(2,'','First step',p.plan(2))
            opened=Interaction(owner)
            await self.activate(w.render(w.Card(owner,2)),'Checklist',opened)
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2")
            self.db.commit()
            await self.activate(self.rendered(opened),'First step',Interaction(owner))
            self.assertEqual(p.checked(2),set())

    async def test_proxy_completion_cannot_bypass_owner_guard(self):
        context=self.ui.Context(Interaction(20));context.completion_user_id='10';context.allow_proxy_completion=True
        await self.app.bot.get_command('done').callback(context,2)
        self.assertIn('Only ginaria',context.messages[0])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_away_person_can_complete_own_work_and_owner_can_credit_them(self):
        owner=301104023405199361;w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away','Out for the day')
            self.assertFalse(self.ui.available(10))
            card=w.Card(10,2,lambda:w.Dashboard(10),Interaction().guild)
            own_done=next(c for c in card.children if getattr(c,'label',None)=='Done')
            self.assertFalse(own_done.disabled)
            ordinary=self.ui.Context(Interaction(10));await self.app.bot.get_command('done').callback(ordinary,2)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(10,1))
            self.assertEqual(self.db.execute('SELECT user_id,actor_id FROM completion_log').fetchall(),[('10','10')])
            self.assertFalse(self.ui.available(10))
            claim=self.ui.Context(Interaction(10));await self.app.bot.get_command('claim').callback(claim,1)
            self.assertIn("You're away today",claim.messages[0])
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=1");self.db.commit()
            card=w.Card(owner,1,lambda:w.Dashboard(owner),Interaction().guild)
            proxy=next(c for c in card.children if str(getattr(c,'label','')).startswith('Done for '))
            self.assertFalse(proxy.disabled)
            request=Interaction(owner);await proxy.callback(request)
            confirmation=request.response.payload['view']
            self.assertIn('even when they are marked away',confirmation.embed.description)
            confirm=next(c for c in confirmation.children if getattr(c,'label',None)=='Confirm')
            completed=Interaction(owner);await confirm.callback(completed)
            self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(15,1),completed.response.payload['embed'].description)
            self.assertEqual(self.db.execute('SELECT user_id,actor_id FROM completion_log').fetchall(),[('10','10'),('10',str(owner))])
            self.assertFalse(self.ui.available(10))

    async def test_away_status_is_visible_and_claim_click_explains_failure(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away','Out for the day')
            card=w.Card(10,2,lambda:w.Dashboard(10),Interaction().guild)
            responsibility=next(field.value for field in card.embed.fields if field.name=='Responsibility')
            self.assertIn('Marked Away today',responsibility)
            mine=w.render(w.Chores(10,who='mine'))
            self.assertIn('marked Away today',' '.join(c.content for c in mine.walk_children() if isinstance(c,discord.ui.TextDisplay)))
            everyone=w.render(w.Chores(20,who='everyone'))
            self.assertIn('Away; available for pickup',' '.join(c.content for c in everyone.walk_children() if isinstance(c,discord.ui.TextDisplay)))
            quick=w.render(w.QuickList(10,'claim'))
            action=next(c.accessory for c in quick.walk_children() if isinstance(c,discord.ui.Section))
            self.assertFalse(action.disabled)
            event=Interaction(10);await action.callback(event)
            self.assertIn("You're away today",event.response.payload['content'])
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())

    async def test_owner_recovery_completion_correction_confirmation_and_guardrails(self):
        owner=301104023405199361;w=self.ui.workspace
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        event=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
        ordinary=w.History(20,2,lambda:w.Dashboard(20))
        self.assertFalse(any(isinstance(c,discord.ui.Select) for c in ordinary.children))
        history=w.History(owner,2,lambda:w.Dashboard(owner))
        picker=self.source_picker(history);picker._values=[str(event)]
        interaction=Interaction(owner);await picker.callback(interaction)
        confirmation=interaction.response.payload['view']
        self.assertEqual(confirmation.embed.title,'Correct completion?')
        self.assertIn('10 points',confirmation.embed.description)
        confirm=next(c for c in confirmation.children if getattr(c,'label',None)=='Confirm')
        await confirm.callback(Interaction(20))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
        self.db.execute("UPDATE users SET points=15 WHERE id='10'");self.db.commit()
        await confirm.callback(Interaction(owner))
        self.assertIsNone(self.db.execute('SELECT undone_at FROM completion_log').fetchone()[0])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM owner_action_log').fetchone(),(0,))


    async def test_owner_recovery_completion_correction_transaction_rolls_back(self):
        owner=301104023405199361
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        event=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
        self.db.execute("CREATE TRIGGER fail_correction BEFORE INSERT ON owner_action_log BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        with self.assertRaises(Exception):self.ui.owner_undo_completion(owner,event)
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(1,))
        self.assertIsNone(self.db.execute('SELECT undone_at FROM completion_log').fetchone()[0])

    async def resolved_review_fixture(self):
        result=self.ui.save_feedback(1,10,'Kid','Too hard','afternoon','8','recovery-review',self.ui.feedback_context(1))
        review=self.db.execute('SELECT MAX(id) FROM chore_feedback').fetchone()[0]
        self.db.execute('UPDATE chore_feedback SET reviewed=1 WHERE id=?',(review,));self.db.commit()
        return review

    async def test_owner_recovery_review_reopen_confirmation_permissions_and_no_dm(self):
        owner=301104023405199361;w=self.ui.workspace
        review=await self.resolved_review_fixture()
        view=w.Inbox(owner,resolved=True)
        self.assertFalse(await view.interaction_check(Interaction(10)))
        self.assertFalse(any(getattr(c,'label',None)=='Reopen review' for c in w.Inbox(10,resolved=True).children))
        reopen=next(c for c in view.children if getattr(c,'label',None)=='Reopen review')
        bad=Interaction(10);await reopen.callback(bad)
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback WHERE id=?',(review,)).fetchone(),(1,))
        good=Interaction(owner);await reopen.callback(good)
        confirmation=good.response.payload['view']
        self.assertIn('Reopen this review',confirmation.embed.title)
        confirm=next(c for c in confirmation.children if getattr(c,'label',None)=='Confirm')
        await confirm.callback(Interaction(20))
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback WHERE id=?',(review,)).fetchone(),(1,))
        await asyncio.gather(confirm.callback(Interaction(owner)),confirm.callback(Interaction(owner)))
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback WHERE id=?',(review,)).fetchone(),(0,))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM owner_action_log WHERE action='reopen_review'").fetchone(),(1,))
        self.dm.send.assert_not_awaited()
        self.assertIn('1 of 1 open reviews',w.Inbox(owner).embed.description)

    async def test_owner_recovery_review_reopen_rolls_back_if_audit_fails(self):
        owner=301104023405199361;w=self.ui.workspace
        review=await self.resolved_review_fixture()
        view=w.Inbox(owner,resolved=True)
        button=next(c for c in view.children if getattr(c,'label',None)=='Reopen review')
        i=Interaction(owner);await button.callback(i)
        confirm=next(c for c in i.response.payload['view'].children if getattr(c,'label',None)=='Confirm')
        self.db.execute("CREATE TRIGGER fail_reopen BEFORE INSERT ON owner_action_log BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        with self.assertRaises(Exception):await confirm.callback(Interaction(owner))
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback WHERE id=?',(review,)).fetchone(),(1,))

    async def test_owner_recovery_views_fit_discord_and_empty_history(self):
        owner=301104023405199361;w=self.ui.workspace
        self.assertIn('No recorded',w.ResetHistory(owner).embed.description)
        await self.resolved_review_fixture()
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',25,3)");self.db.commit()
        await w.ResetPoints(owner,target='10',confirm=True).apply(Interaction(owner))
        for view in (w.Points(owner),w.ResetHistory(owner),w.Inbox(owner,resolved=True)):
            self.assert_screen_limits(view)
            self.assertTrue(w.render(view).to_components())


    async def test_planning_estimate_validation_and_stale_edit(self):
        p=self.ui.planning
        self.assertIn('saved',p.save_plan(1,'15','Load cups\nLoad plates',p.plan(1)))
        saved=p.plan(1)
        for minutes,text in [('-1','A'),('1.5','A'),('1441','A'),('10','A\na'),('10','x'*81),('10','\n'.join(str(i) for i in range(13)))]:
            self.assertNotIn('saved',p.save_plan(1,minutes,text,saved))
            self.assertEqual(p.plan(1),saved)
        self.assertIn('changed',p.save_plan(1,'20','A',(None,'[]',0)))
        self.assertIn('saved',p.save_plan(1,'','',saved))
        self.assertEqual(p.plan(1)[:2],(None,'[]'))

    async def test_planning_checklist_required_done_and_undo_restores_progress(self):
        p=self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            p.save_plan(2,'20','Sink\nFloor',p.plan(2))
            await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            view=p.Checklist(10,2);picker=self.source_picker(view);picker._values=['0','1']
            await picker.callback(Interaction())
            self.assertTrue(p.complete(2))
            await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
            event=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
            self.assertIn('restored',self.ui.undo_completion(10,event))
            self.assertEqual(p.checked(2),{0,1})


    async def test_planning_checklist_uncheck_reassign_stale_and_next_occurrence(self):
        p=self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            p.save_plan(2,5,'One\nTwo',p.plan(2))
            view=p.Checklist(10,2);picker=self.source_picker(view);picker._values=['0']
            await picker.callback(Interaction())
            await picker.callback(Interaction())
            self.assertEqual(p.checked(2),{0})
            self.assertFalse(any(isinstance(c,discord.ui.Select) for c in p.Checklist(20,2).children))
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2");self.db.commit()
            view=p.Checklist(20,2);select=self.source_picker(view);select._values=[]
            await select.callback(Interaction(10));self.assertEqual(p.checked(2),{0})
            await select.callback(Interaction(20));self.assertEqual(p.checked(2),set())
            select._values=['0'];await p.Checklist(20,2).interaction_check(Interaction(20))
        with self.clock('2026-10-26T10:00:00'):self.assertEqual(p.checked(2),set())


    async def test_planning_checklist_edits_reset_steps_not_estimate_progress(self):
        p=self.ui.planning
        p.save_plan(2,5,'One',p.plan(2))
        view=p.Checklist(10,2);picker=self.source_picker(view);picker._values=['0'];await picker.callback(Interaction())
        p.save_plan(2,10,'One',p.plan(2));self.assertEqual(p.checked(2),{0})
        p.save_plan(2,10,'Different',p.plan(2));self.assertEqual(p.checked(2),set())
        old=p.PlanModal(10,2,lambda:self.ui.workspace.Card(10,2))
        self.assertFalse(await self.ui.workspace.View(10).interaction_check(Interaction(20)))


    async def test_planning_inline_checklist_button_and_estimate(self):
        p=self.ui.planning;w=self.ui.workspace
        p.save_plan(2,15,'Sink',p.plan(2))
        browse=w.Browse(10,'mine')
        self.assertIn('~15 min',str(browse.embed.to_dict()))
        wire=w.render(browse)
        section=self.chore_button_rows(wire)[0]
        self.assertEqual(section.children[1].label,'Done')
        i=Interaction();await section.children[1].callback(i)
        self.assertIsInstance(i.response.payload['view'],p.Checklist)

    async def test_planning_split_copies_estimates_and_checklist(self):
        p=self.ui.planning;w=self.ui.workspace
        self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
        p.save_plan(1,7,'Put dishes away',p.plan(1))
        w.split_daily_shifts(1,self.ui.reassign_snapshot(1))
        pm=self.db.execute('SELECT pm_id FROM chore_shift_splits WHERE original_id=1').fetchone()[0]
        self.assertEqual(p.plan(pm),p.plan(1))

    async def test_planning_reminders_default_off_and_personal_permissions(self):
        p=self.ui.planning
        with self.clock('2026-10-20T09:00:00'):
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
            view=p.Reminders(10);toggle=next(c for c in view.children if getattr(c,'label',None)=='Turn on')
            await toggle.callback(Interaction(20));self.assertEqual(p.settings(10)[0],0)
            await toggle.callback(Interaction(10));self.assertEqual(p.settings(10)[0],1)
            self.assertEqual(p.settings(20)[0],0)
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
            self.assertIn('My bathroom',self.dm.send.call_args.args[0])
            self.assertEqual(p.settings(20)[0],0)

    async def test_planning_reminder_time_validation_and_toggle_off(self):
        p=self.ui.planning;expected=p.settings(10)
        for value in ('','9:00','25:00','09:60',','.join(f'{h:02}:00' for h in range(11))):
            self.assertIn('Use one',p.save_reminders(10,True,value,expected))
        self.assertIn('on',p.save_reminders(10,True,'17:00,09:00',expected))
        self.assertIn('changed',p.save_reminders(10,False,'09:00',expected))
        view=p.Reminders(10);toggle=next(c for c in view.children if getattr(c,'label',None)=='Turn off');await toggle.callback(Interaction())
        with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()

    async def test_planning_reminder_ten_times_modal_and_eleventh_rejected(self):
        import json
        p=self.ui.planning
        times=[f'{h:02}:00' for h in range(10)]
        modal=p.ReminderTimes(10)
        text=', '.join(reversed(times))
        self.assertLessEqual(len(text),modal.times.max_length)
        self.assertIn('10',modal.times.label)
        modal.times._value=text
        await modal.on_submit(Interaction(10))
        saved=p.settings(10)
        self.assertEqual(saved[0],0)
        self.assertEqual(json.loads(saved[1]),times)
        self.assertEqual(p.ReminderTimes(10).times.default,', '.join(times))
        self.assertIn('one to ten',p.save_reminders(10,True,','.join(times+['10:00']),saved))
        self.assertEqual(p.settings(10),saved)
        self.assertIn('on',p.save_reminders(10,True,','.join(times),saved))
        with self.clock('2026-10-20T09:00:00'):
            await p.send_due_reminders()
            await p.send_due_reminders()
        self.dm.send.assert_awaited_once()

    async def test_planning_reminders_deduplicate_concurrent_and_restart(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        with self.clock('2026-10-20T09:01:00'):
            await asyncio.gather(p.send_due_reminders(),p.send_due_reminders())
            await p.send_due_reminders()
        self.dm.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries').fetchall(),[('sent',)])

    async def test_planning_reminders_skip_away_unowned_archived_and_downtime(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        with self.clock('2026-10-20T09:16:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()
        self.ui.attendance.add('10','2026-10-20','2026-10-20','away')
        with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()
        self.db.execute('UPDATE availability_exceptions SET active=0');self.db.execute("INSERT INTO archived_chores VALUES(2,'10','now')");self.db.commit()
        with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()

    async def test_planning_reminder_failed_send_not_retried(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10));self.dm.send.side_effect=TimeoutError()
        with self.clock('2026-10-20T09:00:00'):
            await p.send_due_reminders();await p.send_due_reminders()
        self.dm.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries').fetchone(),('failed_uncertain',))

    async def test_planning_reminder_optout_during_name_fetch_cancels(self):
        p=self.ui.planning;p.save_reminders(10,True,'09:00',p.settings(10))
        async def fetch(uid):
            p.save_reminders(10,False,'09:00',p.settings(10));return self.dm
        with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):
            with self.clock('2026-10-20T09:00:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT status FROM reminder_deliveries').fetchone(),('canceled',))

    async def test_planning_calendar_week_month_day_private_and_no_mutation(self):
        p=self.ui.planning;w=self.ui.workspace
        before=self.db.execute('SELECT * FROM quests').fetchall()
        day=datetime(2026,10,20).date()
        for view in (p.Calendar(10,day=day),p.Calendar(10,day=day,mode='month'),p.Day(10,day),p.Day(10,day,flexible=True)):
            self.assert_screen_limits(view);self.assertTrue(w.render(view).to_components())
            self.assertFalse(await view.interaction_check(Interaction(20)))
        self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),before)
        month=p.Calendar(10,day=day,mode='month')
        self.assertIn('Mo Tu We Th Fr Sa Su',str(month.embed.to_dict()))
        self.assertEqual(sum(len(c.options) for c in month.children if isinstance(c,discord.ui.Select)),31)

    async def test_planning_calendar_flexible_and_fixed_day_separation(self):
        p=self.ui.planning;day=datetime(2026,10,20).date()
        self.assertNotIn(2,[q[0] for q,uid in p.project(day)])
        self.assertIn(2,[q[0] for q,uid in p.project(day,flexible=True)])
        self.db.execute("UPDATE quests SET frequency='tuesday' WHERE id=2");self.db.commit()
        self.assertIn(2,[q[0] for q,uid in p.project(day)])
        self.assertNotIn(2,[q[0] for q,uid in p.project(day+timedelta(days=1))])

    async def test_planning_calendar_reservations_ongoing_claims_and_handoff(self):
        p=self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            self.db.executemany('INSERT INTO week_signups VALUES(?,?,?)',[(1,'2026-10-18','10'),(1,'2026-10-25','20')]);self.db.commit()
            self.assertEqual(p.owner_on(self.db.execute('SELECT * FROM quests WHERE id=1').fetchone(),datetime(2026,10,25).date()),'10')
            self.assertEqual(p.project(datetime(2026,10,26).date(),20)[0][1],'20')
            self.assertFalse(p.project(datetime(2026,10,26).date(),10))
            self.db.execute("UPDATE quests SET assigned_to='30' WHERE id=1");self.db.commit()
            self.assertEqual(p.project(datetime(2026,10,26).date(),30)[0][1],'30')

    async def test_planning_calendar_moved_occurrence_and_future_details_are_read_only(self):
        p=self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO occurrence_moves VALUES(2,'2026-10-23')");self.db.commit()
            day=datetime(2026,10,23).date()
            self.assertIn(2,[q[0] for q,uid in p.project(day)])
            self.assertNotIn(2,[q[0] for q,uid in p.project(day,flexible=True)])
            view=p.Day(10,day,True);picker=self.source_picker(view);picker._values=['2'];i=Interaction();await picker.callback(i)
            result=i.response.payload['view']
            self.assertNotIn('Done',[getattr(c,'label',None) for c in result.children])
            self.assertIsInstance(result,self.ui.workspace.Card)
            self.assertIn('Actions below apply to the current occurrence',result.embed.description)
            self.assertNotIn('Open current chore',[getattr(c,'label',None) for c in result.children])


    async def test_planning_dashboard_entries_and_large_checklist_limits(self):
        p=self.ui.planning;w=self.ui.workspace
        labels=[getattr(c,'label',None) for c in w.Dashboard(10).children]
        self.assertIn('Calendar',labels);self.assertIn('Chore reminders',labels)
        p.save_plan(2,1440,'\n'.join(f'{i}: '+'x'*70 for i in range(12)),p.plan(2))
        for view in (p.Checklist(10,2),p.Reminders(10),w.Card(10,2),w.Dashboard(301104023405199361)):
            self.assert_screen_limits(view);wire=w.render(view);self.assertTrue(wire.to_components())


    async def test_planning_overdue_checklist_carries_but_skipped_cycle_starts_fresh(self):
        p=self.ui.planning
        self.db.execute("UPDATE quests SET frequency='daily',assigned_to='10' WHERE id=1");self.db.commit()
        with self.clock('2026-10-20T10:00:00'):
            p.save_plan(1,5,'One',p.plan(1));view=p.Checklist(10,1)
            picker=self.source_picker(view);picker._values=['0'];await picker.callback(Interaction())
        with self.clock('2026-10-21T10:00:00'):
            self.assertEqual(p.checked(1),{0})
            self.ui.timing.set_policy(1,'skip')
            view=p.Checklist(10,1);picker=self.source_picker(view);picker._values=['0'];await picker.callback(Interaction())
            self.assertEqual(p.checked(1),{0})
        with self.clock('2026-10-22T10:00:00'):
            self.app.reset_due_quests();self.assertEqual(p.checked(1),set())


    async def test_planning_old_checklist_wording_does_not_restore_old_checks(self):
        p=self.ui.planning
        p.save_plan(2,5,'One',p.plan(2));view=p.Checklist(10,2)
        picker=self.source_picker(view);picker._values=['0'];await picker.callback(Interaction())
        p.save_plan(2,5,'Two',p.plan(2));p.save_plan(2,5,'One',p.plan(2))
        self.assertEqual(p.checked(2),set())


    async def test_planning_checklist_save_rolls_back_on_database_failure(self):
        p=self.ui.planning;p.save_plan(2,5,'One\nTwo',p.plan(2))
        first=p.Checklist(10,2);picker=self.source_picker(first);picker._values=['0'];await picker.callback(Interaction())
        self.db.execute("CREATE TRIGGER fail_check BEFORE INSERT ON checklist_checks WHEN NEW.item=1 BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        view=p.Checklist(10,2);picker=self.source_picker(view);picker._values=['0','1']
        with self.assertRaises(Exception):await picker.callback(Interaction())
        self.assertEqual(p.checked(2),{0})


    async def test_planning_reminder_dst_missing_hour_skipped_repeated_hour_once(self):
        p=self.ui.planning;p.save_reminders(10,True,'02:30',p.settings(10))
        with self.clock('2026-03-08T03:30:00'):await p.send_due_reminders()
        self.dm.send.assert_not_awaited()
        p.save_reminders(10,True,'01:00',p.settings(10))
        for fold in (0,1):
            when=datetime(2026,11,1,1,1,tzinfo=self.app.QUEST_TIMEZONE,fold=fold)
            with patch.object(self.app,'now_local',return_value=when):await p.send_due_reminders()
        self.dm.send.assert_awaited_once()

    async def test_planning_checklist_new_completion_cycle_is_fresh(self):
        p=self.ui.planning
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET frequency='daily' WHERE id=2");self.db.commit()
            p.save_plan(2,5,'One',p.plan(2));view=p.Checklist(10,2)
            picker=self.source_picker(view);picker._values=['0'];await picker.callback(Interaction())
            await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        with self.clock('2026-10-21T10:00:00'):
            self.app.reset_due_quests();self.assertEqual(p.checked(2),set())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))



    async def test_planning_old_checklist_button_never_completes_and_done_awards_once(self):
        p=self.ui.planning;w=self.ui.workspace
        p.save_plan(2,5,'One',p.plan(2))
        old=w.render(w.Browse(10,'mine'))
        section=self.chore_button_rows(old)[0]
        view=p.Checklist(10,2);picker=self.source_picker(view);picker._values=['0'];await picker.callback(Interaction())
        i=Interaction();await section.children[1].callback(i)
        self.assertIsInstance(i.response.payload['view'],w.Browse)
        self.assertIn('changed',i.response.payload['content'])
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
        view=p.Checklist(10,2);done=next(c for c in view.children if getattr(c,'label',None)=='Done')
        await asyncio.gather(done.callback(Interaction()),done.callback(Interaction()))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))


    async def test_planning_metadata_modal_checks_person_and_stale_settings(self):
        p=self.ui.planning;w=self.ui.workspace
        modal=p.PlanModal(10,2,lambda:w.Card(10,2));modal.minutes._value='12';modal.items._value='One\nTwo'
        await modal.on_submit(Interaction(20));self.assertEqual(p.plan(2),(None,'[]',0))
        await modal.on_submit(Interaction());self.assertEqual(p.plan(2)[0],12)
        modal.minutes._value='20';await modal.on_submit(Interaction());self.assertEqual(p.plan(2)[0],12)
        bad=p.PlanModal(10,2,lambda:w.Card(10,2));i=Interaction();i.guild_id=999
        bad.minutes._value='40';await bad.on_submit(i);self.assertEqual(p.plan(2)[0],12)

    async def test_planning_reminder_modal_changes_times_without_opting_in(self):
        p=self.ui.planning
        modal=p.ReminderTimes(10);modal.times._value='10:00, 19:00'
        await modal.on_submit(Interaction(20));self.assertEqual(p.settings(10)[2],0)
        await modal.on_submit(Interaction())
        self.assertEqual(p.settings(10)[:2],(0,'["10:00", "19:00"]'))
        modal.times._value='11:00';await modal.on_submit(Interaction())
        self.assertEqual(p.settings(10)[1],'["10:00", "19:00"]')


    async def test_support_status_preserves_ownership_completion_points_and_history(self):
        p=self.ui.planning
        before=self.db.execute('SELECT * FROM quests').fetchall()
        expected=p.help_snapshot(2)
        self.assertIn('saved',p.report_help(10,2,'Need supplies','Out of cleaner',expected))
        self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),before)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM users').fetchone(),(0,))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
        self.assertIn('Need supplies',p.help_summary(2))
        self.assertIn('Need supplies',str(self.ui.workspace.Browse(10,'mine').embed.to_dict()))
        self.dm.send.assert_not_awaited()

    async def test_household_help_available_without_ownership_or_due_requirement(self):
        p=self.ui.planning;w=self.ui.workspace
        with self.clock('2026-10-23T10:00:00'):
            self.ui.create_chore('Future help example','daily-pm','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Future help example'").fetchone()[0]
            self.db.execute('INSERT INTO occurrence_moves VALUES(?,?)',(qid,'2026-10-24'));self.db.commit()
            self.assertIsNone(w.ownership(qid)[0])
            self.assertFalse(self.ui.timing.ready(qid))
            before=self.db.execute('SELECT * FROM quests WHERE id=?',(qid,)).fetchone()
            panel=w.render(p.HelpStatus(20,qid))
            for label in ('Stuck','Need supplies','Need help'):
                self.assertTrue(any(getattr(c,'label',None)==label for c in panel.walk_children()))
            event=Interaction();await self.activate(panel,'Need help',event)
            self.assertTrue(event.response.payload[1]['ephemeral'])
            event=Interaction(20);await self.activate(panel,'Need supplies',event)
            modal=event.response.payload;modal.note._value='We are out of cleaner.'
            event=Interaction(20);await modal.on_submit(event)
            self.assertEqual(p.help_record(qid)[3],'20')
            self.assertEqual(self.db.execute('SELECT * FROM quests WHERE id=?',(qid,)).fetchone(),before)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone()[0],0)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM users').fetchone()[0],0)
            self.dm.send.assert_not_awaited()
            self.db.execute('UPDATE quests SET completed=1 WHERE id=?',(qid,));self.db.commit()
            closed=p.HelpStatus(20,qid)
            self.assertIn('already done',str(closed.embed.to_dict()))
            self.assertFalse(any(getattr(c,'label',None)=='Need help' for c in closed.children))
            self.assertIn('already done',p.report_help(20,qid,'Need help','More help',p.help_snapshot(qid)))

    async def test_support_reports_permissions_validation_and_stale_updates(self):
        p=self.ui.planning;expected=p.help_snapshot(2)
        self.assertIn('saved',p.report_help(20,1,'Stuck','Cannot reach',p.help_snapshot(1)))
        for kind,note in [('Other','Text'),('Stuck',''),('Stuck','x'*501)]:
            self.assertNotIn('saved',p.report_help(10,2,kind,note,expected))
        p.report_help(10,2,'Stuck','Cannot reach',expected)
        self.assertIn('changed',p.report_help(10,2,'Need help','Move furniture',expected))
        self.assertEqual(p.help_record(2)[5],'Cannot reach')
        p.report_help(10,2,'Need help','Move furniture',p.help_snapshot(2))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_help WHERE quest_id=2').fetchone(),(2,))
        self.assertIsNotNone(self.db.execute('SELECT resolved_at FROM chore_help WHERE quest_id=2 ORDER BY id LIMIT 1').fetchone()[0])

    async def test_support_status_survives_reassign_and_definition_edits(self):
        p=self.ui.planning;p.report_help(10,2,'Need help','Heavy basket',p.help_snapshot(2))
        record=p.help_record(2)
        p.save_plan(2,10,'Lift basket',p.plan(2));self.assertEqual(p.help_record(2),record)
        self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2");self.db.commit()
        self.assertEqual(p.help_record(2),record)
        self.assertIn('saved',p.report_help(10,2,'Stuck','Helping after reassignment',p.help_snapshot(2)))
        self.assertIn('saved',p.report_help(20,2,'Need supplies','New owner needs gloves',p.help_snapshot(2)))
        self.assertEqual(p.help_record(2)[3],'20')

    async def test_support_completion_hides_status_undo_restores_it(self):
        p=self.ui.planning
        p.report_help(10,2,'Need help','Heavy',p.help_snapshot(2))
        before=p.help_record(2)
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        self.assertEqual(p.help_summary(2),'')
        event=self.db.execute('SELECT MAX(id) FROM completion_log').fetchone()[0]
        self.ui.undo_completion(10,event)
        self.assertEqual(p.help_record(2),before)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_help').fetchone(),(1,))

    async def test_support_resolve_is_confirmed_shared_and_private_permissions_hold(self):
        p=self.ui.planning;p.report_help(10,2,'Need supplies','Soap',p.help_snapshot(2))
        view=p.HelpStatus(20,2);button=next(c for c in view.children if getattr(c,'label',None)=='Mark resolved')
        self.assertIn('Stuck',[getattr(c,'label',None) for c in view.children])
        wrong=Interaction(10);await button.callback(wrong);self.assertIsNotNone(p.help_record(2))
        i=Interaction(20);await button.callback(i)
        confirm=i.response.payload['view']
        cancel=next(c for c in confirm.children if getattr(c,'label',None)=='Cancel');await cancel.callback(Interaction(20));self.assertIsNotNone(p.help_record(2))
        save=next(c for c in confirm.children if getattr(c,'label',None)=='Confirm')
        await asyncio.gather(save.callback(Interaction(20)),save.callback(Interaction(20)))
        self.assertIsNone(p.help_record(2))
        self.assertEqual(self.db.execute('SELECT resolved_by,resolution FROM chore_help').fetchone(),('20','Marked resolved'))
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
        self.dm.send.assert_not_awaited()

    async def test_support_note_modal_checks_context_and_preserves_notes_on_failure(self):
        p=self.ui.planning
        modal=p.HelpNote(10,2,'Stuck');modal.note._value='Need a hand'
        wrong=Interaction();wrong.guild_id=999;await modal.on_submit(wrong);self.assertIsNone(p.help_record(2))
        await modal.on_submit(Interaction(20));self.assertIsNone(p.help_record(2))
        await modal.on_submit(Interaction());self.assertEqual(p.help_record(2)[5],'Need a hand')
        self.db.execute("CREATE TRIGGER fail_help BEFORE INSERT ON chore_help BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        with self.assertRaises(Exception):p.report_help(10,2,'Need help','Updated',p.help_snapshot(2))
        self.assertEqual(p.help_record(2)[5],'Need a hand')

    async def test_support_resolve_rejects_old_cycle_and_archived_issues_hide(self):
        p=self.ui.planning;p.report_help(10,2,'Stuck','Note',p.help_snapshot(2));expected=p.help_snapshot(2)
        self.db.execute("UPDATE quests SET last_completed='2026-10-20T10:00:00-04:00' WHERE id=2");self.db.commit()
        self.assertIn('changed',p.resolve_help(20,2,expected));self.assertIsNone(p.help_record(2))
        self.assertEqual(self.db.execute('SELECT resolved_at FROM chore_help').fetchone(),(None,))
        p.report_help(10,2,'Need help','Current',p.help_snapshot(2))
        self.db.execute("INSERT INTO archived_chores VALUES(2,'10','now')");self.db.commit()
        self.assertEqual(p.help_summary(2),'')
        self.assertIn('0 active',p.NeedsHelp(10).embed.description)

    async def test_support_duplicate_copies_definition_not_history_or_responsibility(self):
        p=self.ui.planning
        await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
        p.save_plan(2,12,'Sink\nFloor',p.plan(2))
        self.db.execute("UPDATE quests SET notes='Use gloves',category='bathroom',difficulty='hard' WHERE id=2");self.db.commit()
        self.ui.timing.set_policy(2,'skip')
        history=self.db.execute('SELECT * FROM completion_log').fetchall();users=self.db.execute('SELECT * FROM users').fetchall()
        qid,text=p.duplicate(2,'Guest bathroom',p.duplicate_snapshot(2),'copy-1',20)
        self.assertIsNotNone(qid)
        self.assertEqual(self.db.execute('SELECT name,frequency,points,notes,category,difficulty,assigned_to,completed,last_completed,reset_after FROM quests WHERE id=?',(qid,)).fetchone(),('Guest bathroom','weekly',10,'Use gloves','bathroom','hard',None,0,None,None))
        self.assertEqual(p.plan(qid),p.plan(2));self.assertEqual(self.ui.timing.policy(qid),'skip')
        for table in ('claims','week_signups','completion_log','chore_help','checklist_checks','occurrence_moves'):
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM '+table+' WHERE quest_id=?',(qid,)).fetchone(),(0,))
        self.assertEqual(self.db.execute('SELECT * FROM completion_log').fetchall(),history)
        self.assertEqual(self.db.execute('SELECT * FROM users').fetchall(),users)

    async def test_support_duplicate_idempotent_names_archives_and_stale_source(self):
        p=self.ui.planning;expected=p.duplicate_snapshot(2)
        qid,_=p.duplicate(2,'Copy bathroom',expected,'copy-once',10)
        self.assertEqual(p.duplicate(2,'Other name',expected,'copy-once',10)[0],qid)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(),(3,))
        self.db.execute("INSERT INTO archived_chores VALUES(?,'10','now')",(qid,));self.db.commit()
        for name in ('  COPY    bathroom  ','','x'*101):
            self.assertIsNone(p.duplicate(2,name,expected,'new-'+name,10)[0])
        p.save_plan(2,15,'Step',p.plan(2))
        self.assertIn('changed',p.duplicate(2,'Another',expected,'stale',10)[1])

    async def test_support_duplicate_transaction_rolls_back_all_tables(self):
        p=self.ui.planning;p.save_plan(2,5,'One',p.plan(2));self.ui.timing.set_policy(2,'skip')
        before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','chore_plans','chore_checklist_revisions','chore_timing','missed_chore_policy','chore_copies')}
        self.db.execute("CREATE TRIGGER fail_copy BEFORE INSERT ON chore_copies BEGIN SELECT RAISE(ABORT,'fail'); END");self.db.commit()
        with self.assertRaises(Exception):p.duplicate(2,'Copy',p.duplicate_snapshot(2),'failure',10)
        for table,rows in before.items():self.assertEqual(self.db.execute('SELECT * FROM '+table).fetchall(),rows)

    async def test_support_duplicate_modal_review_cancel_permissions_and_repeat_confirm(self):
        p=self.ui.planning
        modal=p.DuplicateModal(20,2);modal.name._value='Guest bath'
        wrong=Interaction(10);await modal.on_submit(wrong);self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(),(2,))
        i=Interaction(20);await modal.on_submit(i)
        review=i.response.payload['view'];self.assertEqual(review.embed.title,'Create this chore copy?')
        self.assertIn('Guest bath',review.embed.description)
        cancel=next(c for c in review.children if getattr(c,'label',None)=='Cancel');await cancel.callback(Interaction(20))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(),(2,))
        confirm=next(c for c in review.children if getattr(c,'label',None)=='Confirm');await confirm.callback(Interaction(10))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(),(2,))
        await asyncio.gather(confirm.callback(Interaction(20)),confirm.callback(Interaction(20)))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(),(3,))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_copies').fetchone(),(1,))

    async def test_support_help_and_duplicate_entries_and_discord_limits(self):
        p=self.ui.planning;w=self.ui.workspace
        self.assertIn('Needs attention',[getattr(c,'label',None) for c in w.Dashboard(10).children])
        p.report_help(10,2,'Need help','x'*500,p.help_snapshot(2))
        card=w.Card(10,2);picker=self.source_picker(card);self.assertIn('Duplicate chore',[o.label for o in picker.options])
        for view in (p.HelpStatus(10,2),p.HelpStatus(20,2),p.NeedsHelp(10),p.HelpHistory(10,2),card,w.Dashboard(301104023405199361)):
            self.assert_screen_limits(view);self.assertTrue(w.render(view).to_components())



    def calendar_navigation_rows(self):
        self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=1")
        self.db.executemany("INSERT INTO quests(name,frequency,points,assigned_to) VALUES(?,'daily',5,'10')",[(f'Daily {i:02}',) for i in range(10)])
        self.db.commit()

    async def test_calendar_navigation_dashboard_defaults_to_today_at_click_time(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-20T23:59:00'):
            dashboard=w.Dashboard(10)
        with self.clock('2026-10-21T00:01:00'):
            i=Interaction()
            await next(c for c in dashboard.children if getattr(c,'label',None)=='Calendar').callback(i)
            view=i.response.payload['view']
            self.assertIsInstance(view,w.Chores)
            self.assertEqual(view.state['day'],'2026-10-21')
            self.assertEqual(view.page,0)
            self.assertEqual(view.state['who'],'everyone')
            self.assertEqual(view.state['mode'],'date')
            self.assert_screen_limits(view)
            self.assertTrue(w.render(view).to_components())

    async def test_calendar_navigation_day_week_month_keep_selected_date_and_scope(self):
        p=self.ui.planning;day=datetime(2026,10,21).date()
        for mode in ('week','month'):
            view=p.Day(10,day,mine=True)
            i=Interaction()
            await next(c for c in view.children if getattr(c,'label',None)==mode.title()).callback(i)
            result=i.response.payload['view']
            self.assertEqual(result.recovery_context['day'],day.isoformat())
            self.assertEqual(result.recovery_context['mode'],mode)
            self.assertTrue(result.recovery_context['mine'])
            self.assert_screen_limits(result)

    async def test_calendar_navigation_day_paging_counts_and_boundaries(self):
        p=self.ui.planning;self.calendar_navigation_rows();day=datetime(2026,10,20).date()
        first=p.Day(10,day,True,mode='month')
        self.assertIn('Page 1 of 3',first.embed.footer.text)
        self.assertIn('Chores 1–5 of 11',first.embed.footer.text)
        next_page=next(c for c in first.children if getattr(c,'label',None)=='Next page')
        i=Interaction();await next_page.callback(i);second=i.response.payload['view']
        self.assertEqual((second.day,second.page,second.mine,second.mode),(day,1,True,'month'))
        i=Interaction();await next(c for c in second.children if getattr(c,'label',None)=='Next >').callback(i)
        last=i.response.payload['view'];self.assertIn('Page 3 of 3',last.embed.footer.text)
        self.assertNotIn('Next page',[getattr(c,'label',None) for c in last.children])
        self.assertIn('Chores 11–11 of 11',last.embed.footer.text)
        i=Interaction();await next(c for c in last.children if getattr(c,'label',None)=='< Prev').callback(i)
        self.assertEqual(i.response.payload['view'].page,1)

    async def test_calendar_navigation_next_previous_today_preserve_scope_reset_page(self):
        p=self.ui.planning;self.calendar_navigation_rows();day=datetime(2026,10,31).date()
        view=p.Day(10,day,True,page=2,mode='month')
        i=Interaction();await next(c for c in view.children if getattr(c,'label',None)=='Next day').callback(i)
        tomorrow=i.response.payload['view'];self.assertEqual((tomorrow.day,tomorrow.page,tomorrow.mine,tomorrow.mode),(datetime(2026,11,1).date(),0,True,'month'))
        i=Interaction();await next(c for c in tomorrow.children if getattr(c,'label',None)=='<< Prev day').callback(i)
        self.assertEqual(i.response.payload['view'].day,day)
        with self.clock('2026-10-20T10:00:00'):
            i=Interaction();await next(c for c in tomorrow.children if getattr(c,'label',None)=='Today').callback(i)
            self.assertEqual(i.response.payload['view'].day,datetime(2026,10,20).date())

    async def test_calendar_navigation_month_and_chore_back_preserve_mode_page(self):
        p=self.ui.planning;day=datetime(2026,10,20).date();self.calendar_navigation_rows()
        month=p.Calendar(10,day=day,mode='month',mine=True)
        picker=self.source_picker(month);picker._values=['20']
        # Month has two pickers: use the second range for the 20th.
        picker=[c for c in month.children if isinstance(c,discord.ui.Select)][1];picker._values=['20']
        i=Interaction();await picker.callback(i);self.assertEqual(i.response.payload['view'].mode,'month')
        with self.clock('2026-10-20T10:00:00'):
            view=p.Day(10,day,True,page=1,mode='month');picker=self.source_picker(view);picker._values=[picker.options[0].value]
            i=Interaction();await picker.callback(i);card=i.response.payload['view']
            i=Interaction();await next(c for c in card.children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(i)
            restored=i.response.payload['view'];self.assertEqual((restored.page,restored.mine,restored.mode),(1,True,'month'))
            i=Interaction();await next(c for c in restored.children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(i)
            self.assertIn('My calendar',i.response.payload['view'].embed.title)
            self.assertTrue(next(c for c in i.response.payload['view'].children if getattr(c,'label',None)=='Month').style==discord.ButtonStyle.primary)


    async def test_calendar_navigation_page_buttons_below_count_and_empty_limits(self):
        p=self.ui.planning;w=self.ui.workspace;self.calendar_navigation_rows();day=datetime(2026,10,20).date()
        view=p.Day(10,day,page=1);wire=w.render(view)
        footer=next(i for i,c in enumerate(wire.children) if isinstance(c,discord.ui.TextDisplay) and 'Page 2 of 3' in c.content)
        paging=next(i for i,c in enumerate(wire.children) if isinstance(c,discord.ui.ActionRow) and any(getattr(b,'label',None)=='Next >' for b in c.children))
        separator=next(i for i,c in enumerate(wire.children) if isinstance(c,discord.ui.Separator))
        self.assertEqual(paging,footer+1);self.assertLess(paging,separator)
        empty=p.Day(20,day,mine=True);self.assertIn('Page 1 of 1',empty.embed.footer.text);self.assertIn('0 chores',empty.embed.footer.text)
        for screen in (view,empty,p.Day(10,day,flexible=True,mode='month')):
            self.assert_screen_limits(screen);self.assertTrue(w.render(screen).to_components())
            self.assertFalse(await screen.interaction_check(Interaction(99)))


    async def test_claim_done_and_repeat_click_awards_once(self):
        claim_view = self.ui.PersonalView(10, selected=1)
        event = Interaction()
        await claim_view.act(event, "claim")
        self.assertEqual(self.db.execute("SELECT user_id FROM claims WHERE quest_id = 1").fetchone(), ('10',))
        first = self.ui.PersonalView(10, "mine", selected=1)
        stale = self.ui.PersonalView(10, "mine", selected=1)
        await asyncio.gather(first.act(Interaction(), "done"), stale.act(Interaction(), "done"))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id = '10'").fetchone(), (5,))
        completed, reset_after = self.db.execute("SELECT completed, reset_after FROM quests WHERE id = 1").fetchone()
        self.assertEqual(completed, 1)
        self.assertIsNotNone(reset_after)
        self.assertEqual(self.ui.rows(10, "open"), [])

    async def test_competing_claims_only_one_wins(self):
        first = self.ui.PersonalView(10, selected=1)
        second = self.ui.PersonalView(20, selected=1)
        await asyncio.gather(first.act(Interaction(10), "claim"), second.act(Interaction(20), "claim"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM claims WHERE quest_id = 1").fetchone(), (1,))
        self.assertEqual(self.ui.rows(20, "mine"), [])

    async def test_release_and_assigned_ownership(self):
        self.assertEqual([r[0] for r in self.ui.rows(10, "mine")], [2])
        self.assertEqual(self.ui.rows(20, "mine"), [])
        wrong = Interaction(20)
        view = self.ui.PersonalView(10, "mine", selected=2)
        self.assertFalse(await view.interaction_check(wrong))
        self.assertNotIn("Release", [c.label for c in view.children if isinstance(c, discord.ui.Button)])
        await self.ui.PersonalView(10, selected=1).act(Interaction(), "claim")
        await self.ui.PersonalView(10, "mine", selected=1).act(Interaction(), "unclaim")
        self.assertEqual([r[0] for r in self.ui.rows(20, "open")], [1])

    async def test_reset_invalidates_old_completion_button(self):
        self.db.execute("INSERT INTO claims VALUES (1, '10')")
        self.db.commit()
        old = self.ui.PersonalView(10, "mine", selected=1)
        await old.act(Interaction(), "done")
        self.db.execute("UPDATE quests SET reset_after = '2020-01-01T00:00:00-05:00' WHERE id = 1")
        self.db.commit()
        self.app.reset_due_quests()
        await self.ui.PersonalView(10, selected=1).act(Interaction(), "claim")
        await old.act(Interaction(), "done")
        self.assertEqual(self.db.execute("SELECT completed FROM quests WHERE id = 1").fetchone(), (0,))
        self.assertEqual(self.db.execute("SELECT points FROM users WHERE id = '10'").fetchone(), (5,))

    async def test_large_list_pagination_and_persistent_launcher(self):
        self.db.executemany("INSERT INTO quests (name) VALUES (?)", [(f"Task {i:03}" + 'x' * 120,) for i in range(65)])
        self.db.commit()
        view = self.ui.PersonalView(10)
        select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        self.assertEqual(len(select.options), 20)
        self.assertTrue(all(len(o.label) <= 100 for o in select.options))
        self.assertLessEqual(len(view.embed.fields[0].value), 1024)
        self.assertTrue(self.ui.Launcher().is_persistent())
        await self.app.bot.setup_hook()
        self.assertTrue(any(v.is_persistent() for v in self.app.bot.persistent_views))
        last = self.ui.PersonalView(10, page=100)
        self.assertEqual(last.page, 3)

    async def test_wrong_channel_rejected_and_no_duplicate_board(self):
        event = Interaction()
        event.channel_id = 99
        self.assertFalse(await self.ui.Launcher().interaction_check(event))
        messages = []
        async def send(content):
            messages.append(content)
        await self.app.bot.get_command("choreboard").callback(SimpleNamespace(send=send))
        self.assertIn("already set up", messages[0])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM chore_board").fetchone(), (1,))

    async def test_interrupted_setup_does_not_post_again(self):
        self.db.execute("DELETE FROM chore_board")
        self.db.commit()
        async def uncertain_send(*args, **kwargs):
            raise TimeoutError("delivery outcome unknown")
        context = SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2), send=uncertain_send)
        with self.assertRaises(TimeoutError):
            await self.app.bot.get_command("choreboard").callback(context)
        messages = []
        async def capture(content, **kwargs):
            messages.append(content)
        context.send = capture
        await self.app.bot.get_command("choreboard").callback(context)
        self.assertEqual(len(messages), 1)
        self.assertIn("won't post a duplicate", messages[0])

    async def test_select_callback_renders_actions(self):
        view = self.ui.PersonalView(10)
        select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        select._values = ['1']
        event = Interaction()
        await select.callback(event)
        selected_view = event.response.payload['view']
        self.assertIn('Claim', [c.label for c in selected_view.children if isinstance(c, discord.ui.Button)])
        mine = self.ui.PersonalView(10, 'mine', selected=2)
        await mine.act(Interaction(), 'done')
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id = 2').fetchone(), (1,))

    def clock(self, stamp):
        instant = datetime.fromisoformat(stamp).replace(tzinfo=self.app.QUEST_TIMEZONE)
        return patch.object(self.app, 'now_local', return_value=instant)

    async def test_weekly_daily_owner_survives_done_and_midnight(self):
        with self.clock('2026-10-19T12:00:00'):
            self.ui.signup(10, 1, self.ui.week_key())
            await self.ui.PersonalView(10, 'mine', selected=1).act(Interaction(), 'done')
            self.assertEqual(self.ui.weekly_owner(1), '10')
            self.assertEqual(self.ui.rows(10, 'mine')[0][0], 2)
        with self.clock('2026-10-20T12:00:00'):
            self.assertIn(1, [r[0] for r in self.ui.rows(10, 'mine')])
            self.assertNotIn(1, [r[0] for r in self.ui.rows(20, 'open')])
            await self.ui.PersonalView(10, 'mine', selected=1).act(Interaction(), 'done')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id = '10'").fetchone(), (10,))

    async def test_exact_sunday_handoff_and_next_week_reservation(self):
        with self.clock('2026-10-19T12:00:00'):
            self.ui.signup(10, 1, self.ui.week_key())
            self.ui.signup(20, 1, self.ui.week_key(1))
        with self.clock('2026-10-25T17:59:59'):
            self.assertEqual(self.ui.weekly_owner(1), '10')
        with self.clock('2026-10-25T18:00:00'):
            self.assertEqual(self.ui.weekly_owner(1), '20')
            self.assertNotIn(1, [r[0] for r in self.ui.rows(10, 'mine')])
            self.assertIn(1, [r[0] for r in self.ui.rows(20, 'mine')])

    async def test_alternating_weeks_and_dst(self):
        self.db.execute("INSERT INTO alternating_members VALUES ('10')")
        self.db.commit()
        for stamp, expected in [('2026-10-19T12:00:00', False), ('2026-10-25T18:00:00', True), ('2026-11-01T17:59:59', True), ('2026-11-01T18:00:00', False), ('2026-11-08T18:00:00', True)]:
            with self.clock(stamp):
                self.assertEqual(self.ui.available(10), expected, stamp)
                self.assertTrue(self.ui.available(20), stamp)
        with self.clock('2026-10-19T12:00:00'):
            self.assertIn("away", self.ui.signup(10, 1, self.ui.week_key()))
            self.assertIn("signed up", self.ui.signup(10, 1, self.ui.week_key(1)))

    async def test_legacy_commands_cannot_bypass_week_owner_or_away(self):
        with self.clock('2026-10-19T12:00:00'):
            self.ui.signup(10, 1, self.ui.week_key())
            messages = []
            async def send(message):
                messages.append(message)
            event = Interaction(20)
            context = SimpleNamespace(author=event.user, guild=event.guild, send=send)
            await self.app.bot.get_command('claim').callback(context, 1)
            await self.app.bot.get_command('done').callback(context, 1)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id = 1').fetchone(), (0,))
            self.assertIsNone(self.db.execute('SELECT user_id FROM claims WHERE quest_id = 1').fetchone())
            self.db.execute("INSERT INTO alternating_members VALUES ('20')")
            self.db.commit()
            await self.app.bot.get_command('claim').callback(context, 1)
            self.assertIn("away", messages[-1])

    async def test_weekly_competition_release_and_completed_preservation(self):
        with self.clock('2026-10-19T12:00:00'):
            first = self.ui.WeeklyView(10, selected=1)
            second = self.ui.WeeklyView(20, selected=1)
            await asyncio.gather(first.act(Interaction()), second.act(Interaction(20)))
            self.assertEqual(self.ui.weekly_owner(1), '10')
            await self.ui.PersonalView(10, 'mine', selected=1).act(Interaction(), 'done')
            await self.ui.WeeklyView(10, selected=1).act(Interaction(), release=True)
            self.assertIsNone(self.ui.weekly_owner(1))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id = 1').fetchone(), (1,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id = '10'").fetchone(), (5,))

    async def test_stale_weekly_click_after_handoff_does_not_reserve_wrong_week(self):
        with self.clock('2026-10-25T17:59:00'):
            old = self.ui.WeeklyView(10, selected=1)
        with self.clock('2026-10-25T18:01:00'):
            await old.act(Interaction())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM week_signups').fetchone(), (0,))

    async def test_weekly_data_persists_and_assigned_chore_cannot_be_reserved(self):
        with self.clock('2026-10-19T12:00:00'):
            self.ui.signup(10, 1, self.ui.week_key(1))
            self.assertIn('no longer', self.ui.signup(20, 2, self.ui.week_key()))
            import sqlite3
            other = sqlite3.connect(Path(self.temp.name) / 'sprig.db')
            self.assertEqual(other.execute('SELECT user_id FROM week_signups').fetchone(), ('10',))
            other.close()

    async def test_new_week_owner_supersedes_previous_occurrence_claim(self):
        with self.clock('2026-10-19T12:00:00'):
            self.ui.signup(20, 1, self.ui.week_key(1))
            self.db.execute("INSERT INTO claims VALUES (1, '10')")
            self.db.commit()
        with self.clock('2026-10-25T18:00:00'):
            self.assertIn(1, [r[0] for r in self.ui.rows(20, 'mine')])
            self.assertIsNone(self.db.execute('SELECT user_id FROM claims WHERE quest_id = 1').fetchone())

    async def test_household_colors_save_ids_defaults_and_survive_nickname_change(self):
        w=self.ui.workspace;guild=SimpleNamespace(id=1)
        members={uid:SimpleNamespace(id=uid,bot=False,guild=guild,display_name='Unrelated nickname',name='account_'+str(uid)) for uid in (20,30)}
        guild.get_member=lambda uid:members.get(uid)
        event=Interaction();event.guild=guild;event.user.guild_permissions=SimpleNamespace(manage_guild=True)
        source=w.HouseholdColors(10,guild,{'kas':'20','zel':'30'})
        before=(self.db.execute('SELECT * FROM alternating_members').fetchall(),self.db.execute('SELECT * FROM availability_defaults').fetchall())
        await source.save(event)
        self.assertEqual(dict(self.db.execute('SELECT role,user_id FROM household_identities')),{'kas':'20','zel':'30'})
        self.assertEqual(dict(self.db.execute('SELECT user_id,color FROM person_colors')),{'20':'pink','30':'orange'})
        members[20].display_name='Changed again';members[30].display_name='Changed too'
        self.assertEqual(w.color_key(20,guild),'pink');self.assertEqual(w.color_key(30,None),'orange')
        self.assertEqual(before,(self.db.execute('SELECT * FROM alternating_members').fetchall(),self.db.execute('SELECT * FROM availability_defaults').fetchall()))
        self.assertFalse(self.db.execute('SELECT * FROM reminder_settings').fetchall())
        self.assertEqual(w.HouseholdColors(10,guild).identities,{'kas':'20','zel':'30'})
        panel=w.render(w.HouseholdColors(10,guild));panel.to_components();self.assertLessEqual(panel.total_children_count,40)
        recovered=w.recovery.restore(10,{'screen':'household_colors'},guild)
        self.assertIsInstance(recovered,w.People)
        self.assertEqual(dict(self.db.execute('SELECT role,user_id FROM household_identities')),{'kas':'20','zel':'30'})

    async def test_household_colors_preserve_custom_and_reject_stale_wrong_duplicate_bot(self):
        w=self.ui.workspace;guild=SimpleNamespace(id=1)
        members={uid:SimpleNamespace(id=uid,bot=uid==40,guild=guild,display_name='Person') for uid in (20,30,40)}
        guild.get_member=lambda uid:members.get(uid)
        def event(uid=10,admin=True):
            i=Interaction(uid);i.guild=guild;i.user.guild_permissions=SimpleNamespace(manage_guild=admin);return i
        self.db.execute("INSERT INTO person_colors VALUES('20','blue')");self.db.commit()
        source=w.HouseholdColors(10,guild,{'kas':'20','zel':'30'})
        for i in (event(20),event(admin=False)):
            await source.save(i);self.assertFalse(self.db.execute('SELECT * FROM household_identities').fetchall())
        await w.HouseholdColors(10,guild,{'kas':'20','zel':'20'}).save(event())
        self.assertFalse(self.db.execute('SELECT * FROM household_identities').fetchall())
        await w.HouseholdColors(10,guild,{'kas':'20','zel':'40'}).save(event())
        self.assertFalse(self.db.execute('SELECT * FROM household_identities').fetchall())
        await source.save(event());self.assertEqual(w.color_key(20),'blue');self.assertEqual(w.color_key(30),'orange')
        stale=w.HouseholdColors(10,guild,colors={'kas':'pink','zel':'keep'})
        self.db.execute("UPDATE person_colors SET color='green' WHERE user_id='20'");self.db.commit()
        await stale.save(event());self.assertEqual(w.color_key(20),'green')
        fresh=w.HouseholdColors(10,guild,colors={'kas':'pink','zel':'keep'})
        await fresh.save(event());self.assertEqual(w.color_key(20),'pink')

    async def test_household_setup_opens_colors_without_saving_attendance(self):
        w=self.ui.workspace;event=Interaction();event.user.guild_permissions=SimpleNamespace(manage_guild=True)
        setup=w.render(w.adapt(self.ui.HouseholdSetup(10),10))
        await self.activate(setup,'Manage people',event)
        self.assertIsInstance(self.rendered(event).source,w.People)
        self.assertFalse(self.db.execute('SELECT * FROM alternating_members').fetchall())
        self.assertFalse(self.db.execute('SELECT * FROM household_identities').fetchall())

    async def test_generic_people_profiles_five_accounts_preserve_history_and_schedules(self):
        w=self.ui.workspace;guild=SimpleNamespace(id=1)
        members={uid:SimpleNamespace(id=uid,bot=False,guild=guild,display_name='Discord '+str(uid),name='user'+str(uid)) for uid in (10,20,30,40,50)}
        guild.get_member=lambda uid:members.get(uid)
        self.db.executemany('INSERT OR IGNORE INTO users(id,points) VALUES(?,?)',[(str(uid),uid) for uid in members])
        self.db.execute("INSERT INTO alternating_members VALUES('20')")
        self.db.execute("INSERT INTO person_colors VALUES('30','blue')");self.db.commit()
        before=(self.db.execute('SELECT * FROM users').fetchall(),self.db.execute('SELECT * FROM alternating_members').fetchall(),self.db.execute('SELECT * FROM quests').fetchall())
        for uid,name,color,icon in ((10,'Katie','green','🌿'),(20,'Kas','pink','🌸'),(30,'Zel','orange','🌙'),(40,'Dar','lavender','⭐'),(50,'John','blue','🍃')):
            self.assertIn('saved',w.save_profile(uid,name,icon,color,(None,('blue',)) if uid==30 else (None,None)))
        self.assertEqual(before,(self.db.execute('SELECT * FROM users').fetchall(),self.db.execute('SELECT * FROM alternating_members').fetchall(),self.db.execute('SELECT * FROM quests').fetchall()))
        for uid in members:
            members[uid].display_name='Renamed Discord account'
            self.assertNotIn('Renamed Discord account',w.person(uid,guild))
        self.assertIn('John',w.person(50,None));self.assertIn('🍃',w.person(50,None))
        self.assertEqual(w.color_key(30,None),'orange')
        people=w.People(10,guild);self.assertEqual(set(people.name_ids),{'10','20','30','40','50'})
        self.assertEqual(w.People(10,guild,query='John').name_ids,['50'])
        self.assertFalse(self.db.execute('SELECT * FROM reminder_settings').fetchall())
        for source in (people,w.PersonProfile(10,'50',guild)):
            panel=w.render(source);panel.to_components();self.assertLessEqual(panel.total_children_count,40)
            recovered=w.recovery.restore(10,w.recovery.bookmark(source),guild)
            self.assertEqual(w.recovery.bookmark(recovered),w.recovery.bookmark(source))

    async def test_generic_profile_edit_permissions_stale_and_atomic_rollback(self):
        w=self.ui.workspace;source=w.PersonProfile(10,'20')
        modal=w.ProfileModal(source);modal.name._value='A new name';modal.icon._value='🌿'
        event=Interaction(20);event.user.guild_permissions=SimpleNamespace(manage_guild=True)
        await modal.on_submit(event);self.assertFalse(self.db.execute('SELECT * FROM household_profiles').fetchall())
        event=Interaction();event.user.guild_permissions=SimpleNamespace(manage_guild=False)
        await modal.on_submit(event);self.assertFalse(self.db.execute('SELECT * FROM household_profiles').fetchall())
        event.user.guild_permissions.manage_guild=True
        await modal.on_submit(event);self.assertEqual(self.db.execute("SELECT display_name,icon FROM household_profiles WHERE user_id='20'").fetchone(),('A new name','🌿'))
        await modal.on_submit(event);self.assertEqual(self.db.execute("SELECT revision FROM household_profiles WHERE user_id='20'").fetchone(),(1,))
        expected=(None,None)
        self.db.execute("CREATE TRIGGER block_profile_color BEFORE INSERT ON person_colors WHEN NEW.user_id='30' BEGIN SELECT RAISE(ABORT,'test failure'); END;");self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):w.save_profile('30','Test','🌙','orange',expected)
        self.assertIsNone(self.db.execute("SELECT * FROM household_profiles WHERE user_id='30'").fetchone())
        self.assertIn('Choose',w.save_profile('30','bad\nname','','blue',expected))

    async def test_generic_person_calendar_keeps_person_on_day_and_week(self):
        w=self.ui.workspace
        self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=1");self.db.commit()
        with self.clock('2026-11-08T09:00:00'):
            event=Interaction();event.user.guild_permissions=SimpleNamespace(manage_guild=True)
            panel=w.render(w.PersonProfile(10,'20',event.guild))
            await self.activate(panel,'Calendar',event);calendar=self.rendered(event)
            self.assertEqual(calendar.source.state['who'],'20')
            self.assertTrue(all(uid=='20' for _,_,uid in calendar.source.entries))
            event=Interaction();await self.activate(calendar,'Week view',event)
            self.assertEqual(self.rendered(event).source.state['who'],'20')
            self.assertEqual(self.rendered(event).source.state['mode'],'week')
            self.assertTrue(all(uid=='20' for _,_,uid in self.rendered(event).source.entries))

    async def test_household_setup_requires_admin_and_selection(self):
        view = self.ui.HouseholdSetup(10)
        event = Interaction()
        event.user.guild_permissions = SimpleNamespace(manage_guild=False)
        self.assertFalse(await view.interaction_check(event))
        event.user.guild_permissions.manage_guild = True
        self.assertTrue(await view.interaction_check(event))
        await view.save(event)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM alternating_members').fetchone(), (0,))
        with self.clock('2026-10-19T12:00:00'):
            view.members = ['10', '30']
            await view.save(event)
            self.assertFalse(self.ui.available(10))
            self.assertFalse(self.ui.available(30))
            self.assertTrue(self.ui.available(20))

    async def test_add_form_preserves_existing_and_blocks_duplicate(self):
        before = self.db.execute('SELECT * FROM quests ORDER BY id').fetchall()
        message = self.ui.create_chore('  Sweep   kitchen ', 'daily', '', 'Afternoon')
        self.assertIn('Added', message)
        self.assertEqual(self.db.execute("SELECT frequency, points, notes, assigned_to FROM quests WHERE name = 'Sweep kitchen'").fetchone(), ('daily', 5, 'Afternoon', None))
        self.assertIn('already exists', self.ui.create_chore('sweep kitchen', 'daily', '5', ''))
        self.assertEqual(self.db.execute('SELECT * FROM quests ORDER BY id LIMIT 2').fetchall(), before)
        self.assertIn('already exists', self.ui.create_chore('Fill dishwasher', 'daily', '5', ''))

    async def test_starting_points_default_five_and_explicit_zero_allowed(self):
        self.assertEqual(self.ui.AddChoreModal(10,'daily').points.default,'5')
        self.ui.create_chore('Free chore','daily','0','')
        self.assertEqual(self.db.execute("SELECT points FROM quests WHERE name='Free chore'").fetchone()[0],0)
        self.ui.update_chore(2,'My bathroom','weekly','','',self.ui.snapshot(2))
        self.assertEqual(self.db.execute('SELECT points FROM quests WHERE id=2').fetchone()[0],5)

    async def test_add_form_rejects_bad_input_without_writes(self):
        for name, frequency, points in [(' ', 'daily', '0'), ('New', 'yearly', '0'), ('New', 'daily', '-1'), ('New', 'daily', 'many')]:
            self.ui.create_chore(name, frequency, points, '')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(), (2,))

    async def test_add_menu_opens_modal_and_admin_submit(self):
        menu = self.ui.AddChoreMenu(10)
        event = Interaction()
        event.user.guild_permissions = SimpleNamespace(manage_guild=True)
        self.assertTrue(await menu.interaction_check(event))
        menu.children[0]._values = ['monthly']
        await menu.children[0].callback(event)
        modal = event.response.payload
        self.assertEqual(modal.frequency, 'monthly')
        modal.name._value = 'Clean microwave and turntable'
        modal.notes._value = 'Include turntable'
        modal.points._value = '0'
        await modal.on_submit(event)
        self.assertEqual(self.db.execute("SELECT frequency FROM quests WHERE name = 'Clean microwave and turntable'").fetchone(), ('monthly',))
        await modal.on_submit(event)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(), (3,))

    async def test_add_modal_rechecks_permissions_and_location(self):
        modal = self.ui.AddChoreModal(10, 'daily')
        modal.name._value = 'Should not be added'
        for user_id, admin, channel in [(20, True, 2), (10, True, 99)]:
            event = Interaction(user_id)
            event.user.guild_permissions = SimpleNamespace(manage_guild=admin)
            event.channel_id = channel
            await modal.on_submit(event)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone(), (2,))

    async def test_panel_refresh_edits_saved_message_without_posting_new_board(self):
        edits, notices = [], []
        async def edit(**kwargs):
            edits.append(kwargs)
        async def fetch(message_id):
            self.assertEqual(message_id, 3)
            return SimpleNamespace(author=SimpleNamespace(id=777), edit=edit)
        async def send(content):
            notices.append(content)
        self.app.bot._connection.user = SimpleNamespace(id=777)
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2, fetch_message=fetch), send=send)
        await self.app.bot.get_command('refreshchoreboard').callback(ctx)
        self.assertEqual(len(edits), 1)
        self.assertIn('Manage chores', [c.label for c in edits[0]['view'].children])
        self.assertEqual(self.db.execute('SELECT message_id FROM chore_board').fetchone(), ('3',))

    async def test_everyone_can_add_without_admin(self):
        event=Interaction()
        event.user.guild_permissions=SimpleNamespace(manage_guild=False)
        menu=self.ui.AddChoreMenu(10)
        self.assertTrue(await menu.interaction_check(event))
        modal=self.ui.AddChoreModal(10,'daily')
        modal.name._value='Sweep patio'
        modal.notes._value=''
        modal.points._value=''
        await modal.on_submit(event)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quests WHERE name = 'Sweep patio'").fetchone(),(1,))

    async def test_remove_requires_confirmation_and_restore_keeps_data(self):
        self.db.execute("INSERT INTO claims VALUES (1,'10')")
        self.db.commit()
        before=self.db.execute('SELECT * FROM quests WHERE id=1').fetchone()
        view=self.ui.RemoveChoreView(10,selected=1)
        self.assertFalse(self.ui.is_archived(1))
        await view.act(Interaction())
        self.assertTrue(self.ui.is_archived(1))
        self.assertNotIn(1,[r[0] for r in self.ui.rows(10,'mine')])
        self.assertIn('no longer',self.ui.signup(10,1,self.ui.week_key()))
        await self.ui.RemoveChoreView(10,removed=True,selected=1).act(Interaction())
        self.assertEqual(self.db.execute('SELECT * FROM quests WHERE id=1').fetchone(),before)
        self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone(),('10',))

    async def test_removed_chore_cannot_complete_through_old_button(self):
        await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
        old=self.ui.PersonalView(10,'mine',selected=1)
        await self.ui.RemoveChoreView(10,selected=1).act(Interaction())
        await old.act(Interaction(),'done')
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(0,))

    async def test_removal_rechecks_changed_chore(self):
        stale=self.ui.RemoveChoreView(10,selected=1)
        await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
        await stale.act(Interaction())
        self.assertFalse(self.ui.is_archived(1))

    async def test_twice_daily_completion_limits_and_weekly_owner(self):
        with self.clock('2026-10-19T09:00:00'):
            self.ui.create_chore('Dishwasher filling','twice-daily','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Dishwasher filling'").fetchone()[0]
            self.ui.signup(10,qid,self.ui.week_key())
            early=self.ui.PersonalView(10,'mine',selected=qid)
            await early.act(Interaction(),'done')
            await early.act(Interaction(),'done')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
        with self.clock('2026-10-19T11:59:59'):
            self.assertNotIn(qid,[r[0] for r in self.ui.rows(10,'mine')])
        with self.clock('2026-10-19T12:00:00'):
            self.assertIn(qid,[r[0] for r in self.ui.rows(10,'mine')])
            await self.ui.PersonalView(10,'mine',selected=qid).act(Interaction(),'done')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
        with self.clock('2026-10-20T00:00:00'):
            self.assertIn(qid,[r[0] for r in self.ui.rows(10,'mine')])
            self.assertEqual(self.ui.weekly_owner(qid),'10')

    async def test_weekday_stays_hidden_until_due_and_overdue_until_done(self):
        with self.clock('2026-10-19T09:00:00'):
            self.ui.create_chore('Curb trash Wednesday','wednesday','0','Evening')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Curb trash Wednesday'").fetchone()[0]
            self.assertNotIn(qid,[r[0] for r in self.ui.rows(10,'open')])
            self.ui.signup(10,qid,self.ui.week_key())
        with self.clock('2026-10-21T00:00:00'):
            self.assertIn(qid,[r[0] for r in self.ui.rows(10,'mine')])
        with self.clock('2026-10-22T10:00:00'):
            self.assertIn(qid,[r[0] for r in self.ui.rows(10,'mine')])
            await self.ui.PersonalView(10,'mine',selected=qid).act(Interaction(),'done')
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=?',(qid,)).fetchone(),(1,))
        with self.clock('2026-10-27T23:59:59'):
            self.assertNotIn(qid,[r[0] for r in self.ui.rows(20,'open')])
        with self.clock('2026-10-28T00:00:00'):
            self.assertIn(qid,[r[0] for r in self.ui.rows(20,'open')])

    async def test_weekday_created_on_due_day_is_ready_immediately(self):
        with self.clock('2026-10-21T20:00:00'):
            self.ui.create_chore('Wednesday job','wednesday','0','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Wednesday job'").fetchone()[0]
            self.assertTrue(self.ui.ready(qid))

    async def test_weekday_and_twice_daily_resets_across_dst(self):
        from zoneinfo import ZoneInfo
        when=datetime(2026,10,31,20,tzinfo=ZoneInfo('America/New_York'))
        next_reset=self.app.calculate_reset_after(when,'sunday')
        self.assertTrue(next_reset.startswith('2026-11-01T00:00:00-04:00'))
        after_fallback=datetime(2026,11,1,10,tzinfo=ZoneInfo('America/New_York'))
        self.assertEqual(self.app.calculate_reset_after(after_fallback,'twice-daily'),'2026-11-01T12:00:00-05:00')

    async def test_edit_prefilled_form_preserves_completion_and_assignment(self):
        event=Interaction()
        event.user.guild_permissions=SimpleNamespace(manage_guild=False)
        before=self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone()
        expected=self.ui.snapshot(2)
        modal=self.ui.EditChoreModal(10,2,'weekly',expected)
        self.assertEqual(modal.name.default,'My bathroom')
        modal.name._value='Clean my bathroom'
        modal.notes._value='Towels and trash'
        modal.points._value='12'
        await modal.on_submit(event)
        self.assertEqual(self.db.execute('SELECT name,notes,points FROM quests WHERE id=2').fetchone(),('Clean my bathroom','Towels and trash',12))
        self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),before)
        self.assertIn('changed',self.ui.update_chore(2,'Stale overwrite','daily','1','',expected))

    async def test_edit_schedule_retains_earned_points_and_completed_cycle(self):
        with self.clock('2026-10-19T09:00:00'):
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            result=self.ui.update_chore(1,'Fill dishwasher','twice-daily','8','',self.ui.snapshot(1))
            self.assertIn('Saved',result)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
        with self.clock('2026-10-19T12:00:00'):
            self.assertIn(1,[r[0] for r in self.ui.rows(10,'open')])

    async def test_edit_duplicate_and_week_signup_incompatible_schedule(self):
        with self.clock('2026-10-19T09:00:00'):
            self.assertIn('already',self.ui.update_chore(1,'My bathroom','daily','5','',self.ui.snapshot(1)))
            self.ui.signup(10,1,self.ui.week_key())
            self.assertIn('Release',self.ui.update_chore(1,'Fill dishwasher','monthly','5','',self.ui.snapshot(1)))
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=1').fetchone(),('daily',))

    async def test_weekday_picker_opens_named_schedule_form(self):
        picker=self.ui.WeekdayMenu(10)
        picker.children[0]._values=['wednesday']
        event=Interaction()
        self.assertTrue(await picker.interaction_check(event))
        await picker.children[0].callback(event)
        self.assertEqual(event.response.payload.frequency,'wednesday')

    async def test_board_link_available_to_non_admin_in_another_channel(self):
        messages=[]
        async def send(message,**kwargs):
            messages.append(message)
        channel=SimpleNamespace(permissions_for=lambda member:SimpleNamespace(view_channel=True,read_message_history=True))
        ctx=SimpleNamespace(guild=SimpleNamespace(id=1,get_channel=lambda cid:channel if cid==2 else None),author=SimpleNamespace(id=20),channel=SimpleNamespace(id=99),send=send)
        before=self.db.execute('SELECT * FROM chore_board').fetchall()
        await self.app.bot.get_command('board').callback(ctx)
        self.assertIn('https://discord.com/channels/1/2/3',messages[0])
        self.assertEqual(self.db.execute('SELECT * FROM chore_board').fetchall(),before)

    async def test_board_link_never_exposes_other_server_or_hidden_channel(self):
        messages=[]
        async def send(message,**kwargs):
            messages.append(message)
        hidden=SimpleNamespace(permissions_for=lambda member:SimpleNamespace(view_channel=False,read_message_history=False))
        for guild in [None,SimpleNamespace(id=99),SimpleNamespace(id=1,get_channel=lambda cid:hidden)]:
            await self.app.bot.get_command('board').callback(SimpleNamespace(guild=guild,author=SimpleNamespace(id=20),send=send))
        self.assertTrue(all('https://' not in m for m in messages))

    async def test_board_shortcut_does_not_recreate_pending_panel(self):
        self.db.execute("UPDATE chore_board SET message_id='pending'")
        self.db.commit()
        messages=[]
        async def send(message,**kwargs):
            messages.append(message)
        await self.app.bot.get_command('board').callback(SimpleNamespace(send=send))
        self.assertEqual(self.db.execute('SELECT message_id FROM chore_board').fetchone(),('pending',))
        self.assertIn('check setup',messages[0])

    async def test_chores_prefix_opens_controls_here_without_jump(self):
        messages=[]
        async def send(content=None,**kwargs):
            messages.append((content,kwargs))
        channel=SimpleNamespace(permissions_for=lambda user:SimpleNamespace(view_channel=True,read_message_history=True))
        ctx=SimpleNamespace(interaction=None,guild=SimpleNamespace(id=1,get_channel=lambda cid:channel),channel=SimpleNamespace(id=99),author=SimpleNamespace(id=10),send=send)
        await self.app.bot.get_command('chores').callback(ctx)
        content,options=messages[0]
        self.assertNotIn('https://discord.com/',content)
        self.assertIn('starter message is public',content)
        self.assertIn('Tap **Help**',content)
        self.assertFalse(options['ephemeral'])
        self.assertIn('Chores',[c.label for c in options['view'].children])
        self.assertNotIn('Pick up chores',[c.label for c in options['view'].children])
        self.assertIsNone(options['view'].timeout)

    async def test_slash_chores_is_private_and_actions_stay_private(self):
        messages=[]
        async def send(content=None,**kwargs):
            messages.append((content,kwargs))
        ctx=SimpleNamespace(interaction=object(),guild=SimpleNamespace(id=1),channel=SimpleNamespace(id=2),author=SimpleNamespace(id=10),send=send)
        await self.app.bot.get_command('chores').callback(ctx)
        self.assertTrue(messages[0][1]['ephemeral'])
        panel=messages[0][1]['view']
        self.assertIsInstance(panel.source,self.ui.workspace.Chores)
        event=Interaction();await self.activate(panel,'Available',event)
        sheet=self.rendered(event)
        picker=next(c for c in sheet.walk_children() if isinstance(c,discord.ui.Select))
        picker._values=['0'];event=Interaction();await picker.callback(event)
        self.assertIsInstance(event.response.wire_payload,dict)  # Edit the existing private message, never send a new public reply.
        self.assertIsInstance(self.rendered(event).source,self.ui.workspace.Card)

    async def test_private_panel_does_not_bypass_hidden_channel(self):
        hidden=SimpleNamespace(permissions_for=lambda user:SimpleNamespace(view_channel=False,read_message_history=False))
        event=Interaction()
        event.channel_id=99
        event.guild.get_channel=lambda cid:hidden
        self.assertFalse(await self.ui.Launcher().interaction_check(event))
        self.assertTrue(event.response.payload[1]['ephemeral'])

    async def test_two_weekdays_due_overdue_and_next_occurrence(self):
        with self.clock('2026-10-19T10:00:00'):
            self.assertIn('Added',self.ui.create_chore('Morning room trash','days:tuesday,friday','0',''))
            qid=self.db.execute("SELECT id FROM quests WHERE name='Morning room trash'").fetchone()[0]
            self.assertFalse(self.ui.ready(qid))
        with self.clock('2026-10-20T00:00:00'):
            self.assertTrue(self.ui.ready(qid))
        with self.clock('2026-10-22T10:00:00'):
            self.assertTrue(self.ui.ready(qid))
            reset=self.ui.completion_reset(qid,self.app.now_local(),'days:tuesday,friday')
            self.assertTrue(reset.startswith('2026-10-23T00:00:00'))
            self.assertFalse(self.ui.ready(qid))
        with self.clock('2026-10-23T00:00:00'):
            self.assertTrue(self.ui.ready(qid))

    async def test_alternating_monday_away_anchor_and_signups(self):
        with self.clock('2026-10-19T10:00:00'):
            self.ui.create_chore('Recycling','away:monday','0','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Recycling'").fetchone()[0]
            self.assertTrue(self.ui.ready(qid))
            self.assertIn('not scheduled',self.ui.signup(10,qid,self.ui.week_key(1)))
            self.assertIn('signed up',self.ui.signup(10,qid,self.ui.week_key()))
            self.assertNotIn(str(qid),[option.value for child in self.ui.WeeklyView(10,1).children if isinstance(child,discord.ui.Select) for option in child.options])
            reset=self.ui.completion_reset(qid,self.app.now_local(),'away:monday')
            self.assertTrue(reset.startswith('2026-11-02T00:00:00-05:00'))
        with self.clock('2026-10-26T10:00:00'):
            self.assertFalse(self.ui.ready(qid))
        with self.clock('2026-11-02T00:00:00'):
            self.assertTrue(self.ui.ready(qid))

    async def test_alternating_saturday_overdue_does_not_disappear(self):
        with self.clock('2026-10-19T10:00:00'):
            self.ui.create_chore('Yard check','away:saturday','0','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Yard check'").fetchone()[0]
            self.assertFalse(self.ui.ready(qid))
        with self.clock('2026-10-24T00:00:00'):
            self.assertTrue(self.ui.ready(qid))
        with self.clock('2026-10-26T10:00:00'):
            self.assertTrue(self.ui.ready(qid))
            self.assertIn('signed up',self.ui.signup(10,qid,self.ui.week_key()))
            reset=self.ui.completion_reset(qid,self.app.now_local(),'away:saturday')
            self.assertTrue(reset.startswith('2026-11-07T00:00:00-05:00'))

    async def test_alternating_sunday_midnight_is_before_handoff(self):
        with self.clock('2026-10-25T17:59:00'):
            self.assertTrue(self.ui.timing.matches(self.app.now_local().date(),'away:sunday'))
            self.assertFalse(self.ui.timing.matches(self.app.now_local().date(),'home:sunday'))
            self.assertTrue(self.ui.timing.in_week('away:sunday',self.app.now_local().replace(day=18,hour=18)))
        with self.clock('2026-10-25T18:00:00'):
            start=self.app.now_local()
            self.assertFalse(self.ui.timing.in_week('away:monday',start))
            self.assertTrue(self.ui.timing.in_week('home:monday',start))

    async def test_extended_schedule_claim_done_reset_and_reload(self):
        with self.clock('2026-10-19T10:00:00'):
            self.ui.create_chore('Alternating recycling','away:monday','4','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Alternating recycling'").fetchone()[0]
            await self.ui.PersonalView(10,selected=qid).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=qid).act(Interaction(),'done')
            row=self.db.execute('SELECT completed,reset_after FROM quests WHERE id=?',(qid,)).fetchone()
            self.assertEqual(row[0],1)
            self.assertTrue(row[1].startswith('2026-11-02'))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],4)
            from chore_timing import ChoreTiming
            timing=ChoreTiming(vars(self.app),self.db)
            self.assertFalse(timing.ready(qid))
        with self.clock('2026-10-26T10:00:00'):
            self.app.reset_due_quests()
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=?',(qid,)).fetchone()[0],1)
        with self.clock('2026-11-02T00:00:00'):
            self.app.reset_due_quests()
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=?',(qid,)).fetchone()[0],0)
            self.assertTrue(timing.ready(qid))

    async def test_repeat_picker_creates_and_edits_with_canonical_days(self):
        menu=self.ui.RepeatMenu(10,'two-days')
        menu.children[0]._values=['friday','tuesday']
        event=Interaction()
        await menu.children[0].callback(event)
        self.assertEqual(event.response.payload.frequency,'days:tuesday,friday')
        expected=self.ui.snapshot(1)
        menu=self.ui.RepeatMenu(10,'alternating',1,expected,'home')
        menu.children[0]._values=['saturday']
        event=Interaction()
        await menu.children[0].callback(event)
        self.assertEqual(event.response.payload.frequency,'home:saturday')
        self.assertEqual(event.response.payload.expected,expected)
        other=Interaction(20)
        self.assertFalse(await menu.interaction_check(other))

    async def test_roster_weekly_owner_done_and_unclaimed(self):
        with self.clock('2026-10-19T10:00:00'):
            self.ui.signup(20,1,self.ui.week_key())
            self.db.execute('UPDATE quests SET completed=1 WHERE id=1')
            self.db.commit()
            self.ui.create_chore('Sweep kitchen','daily','0','')
            rows=self.ui.responsibility_rows()
            filling=next(r for r in rows if r[1]==1)
            self.assertEqual((filling[0],filling[4]),('20','Weekly sign-up'))
            self.assertIn('Done',filling[5])
            self.assertTrue(any(r[0] is None and r[2]=='Sweep kitchen' for r in rows))
            self.assertEqual(next(r for r in rows if r[1]==2)[0],'10')

    async def test_roster_next_week_ignores_current_claim_and_reservation(self):
        with self.clock('2026-10-19T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES (1,'20')")
            self.db.commit()
            self.assertEqual(next(r for r in self.ui.responsibility_rows() if r[1]==1)[0],'20')
            self.assertIsNone(next(r for r in self.ui.responsibility_rows(1) if r[1]==1)[0])
            self.ui.signup(10,1,self.ui.week_key(1))
            self.assertEqual(next(r for r in self.ui.responsibility_rows(1) if r[1]==1)[0],'10')

    async def test_roster_excludes_archived_and_wrong_alternating_week(self):
        with self.clock('2026-10-19T10:00:00'):
            self.ui.create_chore('Away recycling','away:monday','0','')
            self.db.execute("INSERT INTO archived_chores VALUES (2,'10','test')")
            self.db.commit()
            self.assertNotIn(2,[r[1] for r in self.ui.responsibility_rows()])
            self.assertNotIn('Away recycling',[r[2] for r in self.ui.responsibility_rows(1)])
            self.assertIn('Away recycling',[r[2] for r in self.ui.responsibility_rows()])

    async def test_roster_launcher_private_and_navigation_refreshes(self):
        with self.clock('2026-10-19T10:00:00'):
            event=Interaction()
            button=next(c for c in self.ui.Launcher(legacy=True).children if c.label=='Household')
            await button.callback(event)
            options=event.response.payload[1]
            self.assertTrue(options['ephemeral'])
            view=options['view']
            self.assertTrue(await view.interaction_check(event))
            self.assertFalse(await view.interaction_check(Interaction(20)))
            self.assertIsInstance(view,self.ui.workspace.Chores)
            self.assertEqual(view.state['who'],'everyone')
            view=self.ui.workspace.Browse(10,'household')
            await next(c for c in view.children if getattr(c,'label',None)=='Next week').callback(event)
            self.assertEqual(event.response.payload['view'].state['tab'],'next')
            self.assertIn('Next week',event.response.payload['embed'].description)

    async def test_claim_and_done_fast_path_use_single_response(self):
        with self.clock('2026-10-20T10:00:00'):
            claim=Interaction()
            await self.ui.PersonalView(10,selected=1).act(claim,'claim')
            self.assertFalse(claim.response.acknowledged)
            self.assertIsNotNone(claim.response.payload['view'])
            self.assertIsNone(claim.result)
            done=Interaction()
            await self.ui.PersonalView(10,'mine',selected=1).act(done,'done')
            self.assertFalse(done.response.acknowledged)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],5)

    async def test_slow_claim_defers_and_mutates_only_once(self):
        import chore_board
        command=self.app.bot.get_command('claim')
        original=command.callback
        calls=[]
        async def slow(ctx,qid):
            calls.append(qid)
            await asyncio.sleep(0.03)
            await original(ctx,qid)
        with self.clock('2026-10-20T10:00:00'),patch.object(chore_board,'ACTION_ACK_SECONDS',0.001),patch.object(command,'_callback',slow):
            event=Interaction()
            await self.ui.PersonalView(10,selected=1).act(event,'claim')
            self.assertTrue(event.response.acknowledged)
            self.assertIsNotNone(event.result['view'])
            self.assertEqual(calls,[1])
            self.assertEqual(self.db.execute('SELECT count(*) FROM claims WHERE quest_id=1').fetchone()[0],1)

    async def test_roster_reuses_name_lookup_until_expiry_and_prefers_live_cache(self):
        guild=SimpleNamespace(id=1,get_member=lambda uid:None,fetch_member=AsyncMock(return_value=SimpleNamespace(display_name='Katie')))
        import chore_board
        with patch.object(chore_board,'monotonic',return_value=100):
            await self.ui.responsibility_view(10,guild)
            await self.ui.responsibility_view(10,guild,1)
            guild.fetch_member.assert_awaited_once()
        with patch.object(chore_board,'monotonic',return_value=401):
            await self.ui.responsibility_view(10,guild)
            self.assertEqual(guild.fetch_member.await_count,2)
        guild.get_member=lambda uid:SimpleNamespace(display_name='New nickname')
        view=await self.ui.responsibility_view(10,guild)
        self.assertIn('New nickname',str(view.embed.to_dict()))
        self.assertEqual(guild.fetch_member.await_count,2)

    async def test_roster_fetches_uncached_member_nickname(self):
        guild=SimpleNamespace(get_member=lambda uid:None,fetch_member=AsyncMock(return_value=SimpleNamespace(display_name='Katie nickname')))
        view=await self.ui.responsibility_view(10,guild)
        self.assertIn('Katie nickname',str(view.embed.to_dict()))
        self.assertNotIn('Account 10',str(view.embed.to_dict()))
        guild.fetch_member.assert_awaited_once_with(10)

    async def test_roster_uses_existing_user_lookup_when_member_unavailable(self):
        error=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'No access')
        guild=SimpleNamespace(get_member=lambda uid:None,fetch_member=AsyncMock(side_effect=error))
        with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',new=AsyncMock(return_value=SimpleNamespace(display_name='Known user'))) as fetch:
            view=await self.ui.responsibility_view(10,guild)
            self.assertIn('Known user',str(view.embed.to_dict()))
            fetch.assert_awaited_once_with(10)

    async def test_roster_keeps_readable_fallback_when_discord_lookup_fails(self):
        error=discord.NotFound(SimpleNamespace(status=404,reason='Not Found'),'Gone')
        guild=SimpleNamespace(get_member=lambda uid:None,fetch_member=AsyncMock(side_effect=error))
        with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',new=AsyncMock(side_effect=error)):
            view=await self.ui.responsibility_view(10,guild)
            self.assertIn('Unknown user (10)',str(view.embed.to_dict()))

    async def test_roster_paginates_and_missing_members_have_fallback(self):
        with self.clock('2026-10-19T10:00:00'):
            for number in range(25):
                self.ui.create_chore('Chore '+str(number),'daily','0','')
            guild=SimpleNamespace(get_member=lambda uid:None)
            view=self.ui.ResponsibilityView(10,guild)
            self.assertLessEqual(len(view.embed.fields),3)
            self.assertIn('Account 10',str(view.embed.to_dict()))
            ids=[]
            for page in range(3):
                chunk=self.ui.ResponsibilityView(10,guild,page=page)
                ids.extend(r[1] for r in chunk.entries[chunk.page*12:(chunk.page+1)*12])
                self.assertLess(len(str(chunk.embed.to_dict())),6000)
            self.assertEqual(len(ids),27)
            self.assertEqual(len(set(ids)),27)

    async def test_more_menu_groups_describes_and_routes_original_actions(self):
        w=self.ui.workspace
        panel=w.render(w.Card(10,1))
        menu=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Actions…')
        self.assertTrue(all(o.description and o.emoji for o in menu.options))
        labels=[o.label for o in menu.options]
        self.assertIn('➡️ Reassign',labels)
        self.assertIn('Edit chore details',labels)
        self.assertIn('Completion history',labels)
        self.assertEqual(len(set(o.value for o in menu.options)),len(menu.options))
        self.assertEqual(len(menu.options),len(menu._sprig_menu_actions))
        self.assertLessEqual(len(menu.options),25)
        self.assertEqual(sum(isinstance(c,discord.ui.Select) for c in panel.walk_children()),1)
        self.assertFalse(any(label.startswith(('People · ','Schedule · ','Edit · ','Sign up · ')) for label in labels))
        self.assertTrue(menu.options[0].description.startswith('Sign up · '))
        self.assertLess(labels.index('➡️ Reassign'),labels.index('Edit chore details'))
        self.assertLess(labels.index('Edit chore details'),labels.index('Completion history'))
        event=Interaction();await self.activate(panel,'Completion history',event)
        self.assertIsInstance(self.rendered(event).source,w.History)
        event=Interaction();await self.activate(panel,'Edit chore',event)
        self.assertIsInstance(self.rendered(event).source,self.ui.EditChoreView)
        wrong=Interaction(20);await self.activate(panel,'Completion history',wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])

        self.db.execute('UPDATE quests SET completed=1 WHERE id=1');self.db.commit()
        closed=w.render(w.Card(10,1))
        self.assertIn('✅ Done — nice work!',' '.join(c.content for c in closed.walk_children() if isinstance(c,discord.ui.TextDisplay)))

    async def test_chore_details_groups_task_content_in_native_card(self):
        w=self.ui.workspace
        self.db.execute("UPDATE quests SET notes='Wipe the counter and put supplies away.' WHERE id=1");self.db.commit()
        panel=w.render(w.Card(10,1))
        card=next(c for c in panel.children if isinstance(c,discord.ui.Container))
        text='\n'.join(c.content for c in card.walk_children() if isinstance(c,discord.ui.TextDisplay))
        self.assertIn('## Fill dishwasher',text)
        self.assertIn('5 points',text)
        self.assertIn('**To do**',text)
        self.assertIn('Wipe the counter',text)
        self.assertTrue(any(isinstance(c,discord.ui.Separator) for c in card.children))
        self.assertFalse(any(isinstance(c,discord.ui.Button) for c in card.walk_children()))
        self.assertTrue(any(getattr(c,'label',None)=='Claim' for c in panel.walk_children()))
        self.assertLessEqual(panel.total_children_count,40)
        self.assertTrue(all(c['type'] in (1,9,10,12,13,14,17) for c in panel.to_components()))

    async def test_unified_main_screens_eight_rows_attention_context_and_limits(self):
        w=self.ui.workspace
        with self.clock('2026-10-24T10:00:00'):
            for n in range(18):self.ui.create_chore('Main screen '+str(n),'daily','5','Example instructions')
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id>3 AND id<14")
            self.db.execute("INSERT OR REPLACE INTO workspace_preferences VALUES('10',8)");self.db.commit()
            self.ui.planning.report_help(20,2,'Need supplies','No soap',self.ui.planning.help_snapshot(2))
            expected={r[0][0] for r in w.attention_rows()}
            source=w.Chores(10,who='attention')
            self.assertEqual({q[0] for _,q,_ in source.entries},expected)
            for scope in ('mine','unclaimed','everyone','attention'):
                panel=w.render(w.Chores(10,who=scope))
                self.assertTrue(any(isinstance(c,discord.ui.Container) for c in panel.children))
                picker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select))
                self.assertEqual(len(picker.options),4 if scope=='attention' else 8)
                self.assertLessEqual(panel.total_children_count,40)
                texts=' '.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
                self.assertIn('Chores',texts)
                if scope=='attention':self.assertIn('Blocked · Need supplies',texts)
                labels=[c.label for c in panel.walk_children() if isinstance(c,discord.ui.Button)]
                self.assertIn('Needs attention',labels)
                self.assertNotIn('Settings',labels)
                self.assertIn('⚙',labels)
                event=Interaction();await self.activate(panel,'Manage chores',event)
                catalog=self.rendered(event)
                self.assertEqual(catalog.source.state['mode'],'all')
                self.assertEqual(len(next(c for c in catalog.walk_children() if isinstance(c,discord.ui.Select)).options),8)
                self.assertLessEqual(catalog.total_children_count,40)
            panel=w.render(w.Chores(10,who='attention',mode='date',day='2026-10-25'))
            text=' '.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
            self.assertNotIn('Overdue',text)
            self.assertTrue(all(not uid for _,_,uid in panel.source.entries))
            panel=w.render(w.Dashboard(10));event=Interaction()
            await self.activate(panel,'Needs attention',event)
            self.assertIsInstance(self.rendered(event).source,w.Chores)
            self.assertEqual(self.rendered(event).source.state['who'],'attention')

    async def test_other_dates_carries_mine_and_everyone_scope(self):
        w=self.ui.workspace
        for who in ('mine','everyone','unclaimed','attention'):
            with self.subTest(who=who),self.clock('2026-10-23T10:00:00'):
                panel=w.render(w.Chores(10,who=who,day='2026-10-23'))
                event=Interaction();await self.activate(panel,'Other dates',event)
                calendar=self.rendered(event)
                self.assertEqual(calendar.source.state['who'],who)
                self.assertEqual(calendar.source.state['mode'],'date')
                self.assertEqual(calendar.source.state['day'],'2026-10-23')
                labels=('Mine','Available','Everyone','Needs attention')
                tabs=[c for c in calendar.walk_children() if getattr(c,'label',None) in labels]
                self.assertEqual([c.label for c in tabs],list(labels))
                self.assertEqual(sum(c.style==discord.ButtonStyle.primary for c in tabs),1)
                restored=w.recovery.restore(10,calendar.source.recovery_context,event.guild)
                self.assertEqual(restored.state,calendar.source.state)
                event=Interaction();await self.activate(calendar,'Next day >>',event)
                next_day=self.rendered(event)
                self.assertEqual(next_day.source.state['who'],who)
                self.assertEqual(next_day.source.state['day'],'2026-10-24')
                event=Interaction();await self.activate(next_day,'Back to today',event)
                self.assertEqual(self.rendered(event).source.state['who'],who)
                wrong=Interaction(20);await self.activate(calendar,'Everyone',wrong)
                self.assertTrue(wrong.response.payload[1]['ephemeral'])
                event=Interaction();await self.activate(calendar,'Week calendar',event)
                legacy=self.rendered(event)
                self.assertEqual(legacy.source.recovery_context['mine'],who=='mine')
                day=w.render(self.ui.planning.Day(10,datetime(2026,10,23).date(),who=='mine',guild=event.guild))
                event=Interaction();await self.activate(day,'Everyone' if who=='mine' else 'Mine',event)
                self.assertEqual(self.rendered(event).source.mine,who!='mine')

    async def test_personal_marker_colors_and_symbols_share_one_selector(self):
        w=self.ui.workspace
        panel=w.render(w.PersonalSettings(10))
        marker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Name marker')
        self.assertLessEqual(len(marker.options),25)
        self.assertTrue({'red','white','black','brown','star','flower','leaf','moon','paws'}.issubset({o.value for o in marker.options}))
        before=self.ui.planning.settings(10)
        for value in ('red','star','none'):
            marker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Name marker')
            marker._values=[value];event=Interaction();await marker.callback(event)
            panel=self.rendered(event);self.assertEqual(w.color_key(10),value)
        self.assertEqual(self.ui.planning.settings(10),before)
        marker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Name marker')
        marker._values=['paws'];wrong=Interaction(20);await marker.callback(wrong)
        self.assertEqual(w.color_key(10),'none')
        self.assertTrue(wrong.response.payload[1]['ephemeral'])

    async def test_adapted_drop_return_chores_emits_valid_v2_without_double_wrapping(self):
        w=self.ui.workspace
        with self.clock('2026-10-23T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')")
            self.db.execute("INSERT INTO users(id,points) VALUES('10',25)");self.db.commit()
            drop=w.adapt(self.ui.DropChoreView(10,1,self.ui.snapshot(1)),10,lambda:w.Chores(10))
            panel=w.render(drop);event=Interaction();await self.activate(panel,'Confirm drop',event)
            self.assertIsNone(w.ownership(1)[0])
            panel=self.rendered(event);self.assertIsInstance(panel.source,w.Chores)
            self.assertFalse(any(getattr(c,'label',None)=='Chores' for c in panel.walk_children()))
            wrong=Interaction(20);await self.activate(panel,'↻',wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            self.assertTrue(all(c['type'] in (1,9,10,12,13,14,17) for c in panel.to_components()))
            self.assertFalse(any(isinstance(c,discord.ui.Button) for c in panel.children))
            self.assertLessEqual(panel.total_children_count,40)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],25)
            self.assertIsNone(w.ownership(1)[0])
            self.assertIs(w.adapt(panel,10),panel)
            event=Interaction();await self.activate(panel,'↻',event)
            self.assertIsInstance(self.rendered(event).source,w.Chores)

    async def test_inline_personal_settings_save_guard_stale_and_back(self):
        w=self.ui.workspace;p=self.ui.planning
        parent=lambda:w.Chores(10,who='everyone')
        panel=w.render(w.PersonalSettings(10,back=parent))
        self.assertEqual(sum(isinstance(c,discord.ui.Select) for c in panel.walk_children()),2)
        self.assertTrue(any(getattr(c,'label',None)=='Back' for c in panel.walk_children()))
        picker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Chores per page')
        picker._values=['8'];wrong=Interaction(20);await picker.callback(wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        event=Interaction();await picker.callback(event)
        self.assertEqual(w.sheet_size(10),8)
        panel=self.rendered(event);self.assertIsInstance(panel.source,w.PersonalSettings)
        picker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Name marker')
        picker._values=['blue'];event=Interaction();await picker.callback(event)
        self.assertEqual(w.color_key(10),'blue')
        self.assertIn('Name marker saved.',self.rendered(event).layout_plan.slots['footer'][0].content)
        panel=self.rendered(event);before=p.settings(10)
        label=next(c.label for c in panel.walk_children() if getattr(c,'label','') and c.label.startswith('Chore reminders:'))
        event=Interaction();await self.activate(panel,label,event)
        self.assertEqual(p.settings(10)[0],int(not before[0]))
        stale=Interaction();await self.activate(panel,label,stale)
        self.assertEqual(p.settings(10)[0],int(not before[0]))
        panel=self.rendered(event);label=next(c.label for c in panel.walk_children() if getattr(c,'label','') and c.label.startswith('Trade alerts:'))
        event=Interaction();await self.activate(panel,label,event)
        self.assertEqual(self.db.execute("SELECT trade_dm FROM notification_preferences WHERE user_id='10'").fetchone()[0],1)
        panel=self.rendered(event);event=Interaction();await self.activate(panel,'Change times',event)
        modal=event.response.payload;modal.times._value='09:00, 18:00';event=Interaction();await modal.on_submit(event)
        self.assertIsInstance(self.rendered(event).source,w.PersonalSettings)
        self.assertIn('18:00',p.settings(10)[1])
        panel=self.rendered(event);event=Interaction();await self.activate(panel,'Back',event)
        self.assertEqual(self.rendered(event).source.state['who'],'everyone')

    async def test_legacy_personal_and_pickup_entries_route_to_combined_chores(self):
        w=self.ui.workspace
        dashboard=w.render(w.Dashboard(10))
        self.assertFalse(any(getattr(c,'label',None) in ('My chores','Pick up chores') for c in dashboard.walk_children()))
        legacy=self.ui.Launcher(legacy=True)
        for custom,who in [('sprig:mine:v1','mine'),('sprig:open:v1','unclaimed')]:
            button=next(c for c in legacy.children if c.custom_id==custom)
            event=Interaction();await button.callback(event)
            panel=self.rendered(event)
            self.assertIsInstance(panel.source,w.Chores)
            self.assertEqual(panel.source.state['who'],who)
            self.assertTrue(event.response.wire_payload[1]['ephemeral'])
        event=Interaction();await self.activate(w.render(w.Card(10,1)),'Back',event)
        self.assertIsInstance(self.rendered(event).source,w.Chores)

    async def test_dashboard_layout_is_consistent_for_saved_and_fresh_panels(self):
        expected=[('Chores',0),('Who’s home?',1),('Manage chores',1),('Help',1)]
        for timeout in [None,600]:
            view=self.ui.Launcher(timeout=timeout)
            self.assertEqual([(c.label,c.row) for c in view.children],expected)
            self.assertEqual([c.label for c in view.children if c.style==discord.ButtonStyle.primary],['Chores'])
            self.assertTrue(all(c.style==discord.ButtonStyle.secondary for c in view.children if c.label!='Chores'))
            self.assertEqual(len({c.custom_id for c in view.children}),4)

    async def test_reassign_occurrence_retains_points_history_and_blocks_stale(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES (1,'10')")
            self.db.execute("INSERT INTO users(id,points) VALUES ('10',25)")
            self.db.commit()
            before=self.db.execute('SELECT * FROM users').fetchall()
            expected=self.ui.reassign_snapshot(1)
            self.assertIn('reassigned',self.ui.reassign(1,20,'occurrence',expected))
            self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone(),('20',))
            self.assertIn('changed',self.ui.reassign(1,30,'occurrence',expected))
            self.assertEqual(before,self.db.execute('SELECT * FROM users').fetchall())

    async def test_reassign_week_does_not_change_other_week_or_completion(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.ui.signup(30,1,self.ui.week_key(1))
            self.db.execute('UPDATE quests SET completed=1,last_completed=?,reset_after=? WHERE id=1',('2026-10-20T09:00:00-04:00','2026-10-21T00:00:00-04:00'))
            self.db.commit()
            before=self.db.execute('SELECT completed,last_completed,points FROM quests WHERE id=1').fetchone()
            self.assertIn('reassigned',self.ui.reassign(1,20,'week0',self.ui.reassign_snapshot(1)))
            self.assertEqual(self.ui.weekly_owner(1),'20')
            self.assertEqual(self.ui.weekly_owner(1,1),'30')
            self.assertEqual(before,self.db.execute('SELECT completed,last_completed,points FROM quests WHERE id=1').fetchone())

    async def test_reassign_checks_away_schedule_and_scope_conflicts(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO alternating_members VALUES ('20')")
            self.db.commit()
            self.assertIn('away',self.ui.reassign(1,20,'week0',self.ui.reassign_snapshot(1)))
            self.assertIn('reassigned',self.ui.reassign(1,20,'week1',self.ui.reassign_snapshot(1)))
            self.assertIn('weekly sign-ups',self.ui.reassign(1,10,'assignment',self.ui.reassign_snapshot(1)))
            self.assertIn('Ongoing assignment',self.ui.reassign(2,10,'week0',self.ui.reassign_snapshot(2)))

    async def test_ongoing_assignment_while_away_allows_done_and_survives_sunday_home_handoff(self):
        w=self.ui.workspace
        self.db.executemany('INSERT INTO alternating_members VALUES(?)',[('20',),('30',)]);self.db.commit()
        with self.clock('2026-11-08T09:00:00'):
            self.assertFalse(self.ui.available(20));self.assertFalse(self.ui.available(30))
            for qid,uid in ((1,20),(2,30)):
                self.assertIn('saved',self.ui.reassign(qid,uid,'assignment',self.ui.reassign_snapshot(qid),actor=10))
                self.assertEqual(w.raw_ownership(qid)[0],str(uid))
                self.assertIsNone(w.ownership(qid)[0])
            before=self.db.execute('SELECT * FROM availability_defaults').fetchall()
            event=Interaction(20);ctx=self.ui.Context(event)
            await self.app.bot.get_command('done').callback(ctx,1)
            self.assertIn('completed',' '.join(ctx.messages))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT * FROM availability_defaults').fetchall(),before)
        with self.clock('2026-11-08T18:01:00'):
            self.assertTrue(self.ui.available(20));self.assertTrue(self.ui.available(30))
            self.assertEqual(w.ownership(1)[0],'20');self.assertEqual(w.ownership(2)[0],'30')
            ctx=self.ui.Context(Interaction(20));await self.app.bot.get_command('done').callback(ctx,1)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log WHERE quest_id=1').fetchone(),(1,))

    async def test_away_ongoing_assignment_keeps_conflict_stale_and_occurrence_guards(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO alternating_members VALUES('20')");self.db.commit()
            self.assertIn('away',self.ui.reassign(1,20,'occurrence',self.ui.reassign_snapshot(1)))
            self.ui.signup(10,1,self.ui.week_key())
            self.assertIn('weekly sign-ups',self.ui.reassign(1,20,'assignment',self.ui.reassign_snapshot(1)))
            expected=self.ui.reassign_snapshot(2)
            self.db.execute("UPDATE quests SET notes='Changed instructions' WHERE id=2");self.db.commit()
            self.assertIn('changed',self.ui.reassign(2,20,'assignment',expected))
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),('10',))

    async def test_reassign_ongoing_preserves_name_and_allows_current_occurrence_override(self):
        with self.clock('2026-10-20T10:00:00'):
            self.assertIn('saved',self.ui.reassign(2,20,'assignment',self.ui.reassign_snapshot(2)))
            self.assertEqual(self.db.execute('SELECT name,assigned_to FROM quests WHERE id=2').fetchone(),('My bathroom','20'))
            self.assertIn('regular owner',self.ui.reassign(2,10,'occurrence',self.ui.reassign_snapshot(2)))
            self.ui.signup(10,1,self.ui.week_key())
            self.assertIn('regular owner',self.ui.reassign(1,20,'occurrence',self.ui.reassign_snapshot(1)))

    async def test_reassign_rejects_sunday_rollover_and_future_owner_change(self):
        with self.clock('2026-10-24T10:00:00'):
            expected=self.ui.reassign_snapshot(1)
            self.ui.signup(30,1,self.ui.week_key(1))
            self.assertIn('changed',self.ui.reassign(1,20,'week1',expected))
            expected=self.ui.reassign_snapshot(1)
        with self.clock('2026-10-25T18:00:00'):
            self.assertIn('changed',self.ui.reassign(1,20,'week0',expected))

    async def test_reassign_picker_confirms_only_a_human_in_this_server(self):
        with self.clock('2026-10-20T10:00:00'):
            expected=self.ui.reassign_snapshot(1)
            view=self.ui.ReassignView(10,qid=1,scope='week0',expected=expected)
            picker=next(c for c in view.children if isinstance(c,discord.ui.UserSelect))
            event=Interaction()
            picker._values=[SimpleNamespace(id=99,bot=True,guild=SimpleNamespace(id=1))]
            await picker.callback(event)
            self.assertIn('not a bot',event.response.payload[0][0])
            person=SimpleNamespace(id=20,bot=False,guild=SimpleNamespace(id=1),display_name='New person')
            picker._values=[person]
            await picker.callback(event)
            confirm=event.response.payload['view']
            self.assertIn('New person',str(confirm.embed.to_dict()))
            self.assertIsNone(self.ui.weekly_owner(1))
            await confirm.confirm(event)
            self.assertEqual(self.ui.weekly_owner(1),'20')
            self.assertIn('reassigned',event.result['content'])
            self.assertIsInstance(event.result['view'],self.ui.ReturnView)

    async def test_overview_groups_people_and_unclaimed_without_repeated_paragraphs(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Sweep kitchen','daily','5','')
            self.ui.create_chore('Morning room trash','days:tuesday,friday','5','')
            view=self.ui.ResponsibilityView(10,Interaction().guild)
            groups=[field for field in view.embed.fields if field.name=='Needs someone']
            self.assertEqual(len(groups),1)
            self.assertIn('Sweep kitchen',groups[0].value)
            self.assertIn('🟠 Tue / 🔵 Fri',groups[0].value)
            self.assertNotIn('Scheduled / outstanding next week',str(view.embed.to_dict()))
            self.assertNotIn('Nobody signed up',str(view.embed.to_dict()))
            self.assertLess(len(view.embed.description),400)
            self.assertTrue(all(len(field.value)<=1024 for field in view.embed.fields))

    async def test_reassign_confirm_returns_exact_origin_without_return_page(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for n in range(12):self.ui.create_chore('Return chore '+str(n),'daily','5','')
            origin=w.Chores(10,who='everyone',query='Return',page=1)
            card=w.render(w.Card(10,3,lambda:origin))
            event=Interaction();await self.activate(card,'Reassign',event)
            source=self.rendered(event).source
            self.assertIsInstance(source,self.ui.ReassignView)
            self.assertEqual(source.return_context,w.recovery.bookmark(origin))
            target=SimpleNamespace(id=20,bot=False,guild=SimpleNamespace(id=1),display_name='Kas')
            event=Interaction();await source.show(event,scope='assignment',target=target)
            confirm=w.render(w.adapt(self.rendered(event),10,lambda:origin))
            self.assertEqual(confirm.source.return_context,source.return_context)
            wrong=Interaction(20);await self.activate(confirm,'Confirm reassignment',wrong)
            self.assertIsNone(self.db.execute('SELECT assigned_to FROM quests WHERE id=3').fetchone()[0])
            event=Interaction();await self.activate(confirm,'Confirm reassignment',event)
            returned=self.rendered(event)
            self.assertIsInstance(returned.source,w.Chores)
            self.assertEqual(returned.source.state,origin.state)
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=3').fetchone(),('20',))
            self.assertIn('saved',str(event.result.get('content') or returned.notice))
            await self.activate(confirm,'Confirm reassignment',Interaction())
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=3').fetchone(),('20',))

    async def test_reassign_cancel_and_expiry_restore_origin_without_mutation(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            origin=self.ui.planning.Day(10,self.ui.timing.now().date(),mine=False,mode='month')
            context=w.recovery.bookmark(origin)
            source=self.ui.ReassignView(10,qid=1,scope='assignment',expected=self.ui.reassign_snapshot(1),return_context=context)
            panel=w.render(w.adapt(source,10,lambda:origin))
            event=Interaction();await self.activate(panel,'Cancel',event)
            self.assertIsInstance(self.rendered(event).source,self.ui.planning.Day)
            self.assertEqual(w.recovery.bookmark(self.rendered(event).source),context)
            self.assertIsNone(self.db.execute('SELECT assigned_to FROM quests WHERE id=1').fetchone()[0])
            self.assertEqual(w.recovery.bookmark(source),dict(screen='reassign',parent=context))
            restored=w.recovery.restore(10,w.recovery.bookmark(source),None)
            self.assertIsInstance(restored,self.ui.planning.Day)
            self.assertEqual(w.recovery.bookmark(restored),context)

    async def test_reassign_private_ui_ownership_and_cancel(self):
        event=Interaction()
        view=self.ui.ReassignView(10)
        self.assertTrue(await view.interaction_check(event))
        self.assertFalse(await view.interaction_check(Interaction(20)))
        before=list(self.db.iterdump())
        await view.cancel(event)
        self.assertEqual(before,list(self.db.iterdump()))

    async def test_rainbow_days_match_legend_schedules_and_weekday_picker(self):
        from chore_timing import WEEKDAYS,DAY_COLORS,DAY_LEGEND
        colors=['🔴','🟠','🟡','🟢','🔵','🟣','🩷']
        self.assertEqual(list(DAY_COLORS.values()),colors)
        picker=self.ui.WeekdayMenu(10).children[0]
        for day,color,option in zip(WEEKDAYS,colors,picker.options):
            self.assertIn(color,self.ui.timing.label(day))
            self.assertIn(day.capitalize(),self.ui.timing.label(day))
            self.assertEqual(str(option.emoji),color)
        self.assertIn('🟠',self.ui.timing.label('days:tuesday,friday'))
        self.assertIn('🔵',self.ui.timing.label('days:tuesday,friday'))
        self.assertIn('🟣',self.ui.timing.label('away:saturday'))
        view=self.ui.ResponsibilityView(10,Interaction().guild)
        self.assertIn(DAY_LEGEND,view.embed.description)

    async def test_missed_policy_defaults_keep_and_weekday_skip_expires_at_midnight(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Tuesday cleanup','tuesday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Tuesday cleanup'").fetchone()[0]
            self.assertEqual(self.ui.timing.policy(qid),'keep')
            self.ui.signup(10,qid,self.ui.week_key())
            self.assertIn('Saved',self.ui.timing.set_policy(qid,'skip'))
        with self.clock('2026-10-20T23:59:59'):
            self.app.reset_due_quests()
            self.assertTrue(self.ui.ready(qid))
        with self.clock('2026-10-21T00:00:00'):
            self.app.reset_due_quests()
            self.assertFalse(self.ui.ready(qid))
            self.assertEqual(self.ui.weekly_owner(qid),'10')
            self.assertEqual(self.db.execute('SELECT completed,last_completed FROM quests WHERE id=?',(qid,)).fetchone(),(0,None))
        with self.clock('2026-10-27T00:00:00'):
            self.app.reset_due_quests()
            self.assertTrue(self.ui.ready(qid))

    async def test_keep_overdue_and_switch_to_skip_preserves_points(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Tuesday bins','tuesday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Tuesday bins'").fetchone()[0]
            self.db.execute('INSERT INTO claims VALUES (?,?)',(qid,'10'))
            self.db.execute("INSERT INTO users(id,points) VALUES ('10',30)")
            self.db.commit()
        with self.clock('2026-10-22T10:00:00'):
            self.app.reset_due_quests()
            self.assertTrue(self.ui.ready(qid))
            self.ui.timing.set_policy(qid,'skip')
            self.assertFalse(self.ui.ready(qid))
            self.assertIsNone(self.db.execute('SELECT user_id FROM claims WHERE quest_id=?',(qid,)).fetchone())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],30)

    async def test_daily_and_twice_daily_skip_only_release_expired_occurrence(self):
        for frequency,before,after in [('daily','2026-10-20T23:59:00','2026-10-21T00:00:00'),('twice-daily','2026-10-20T11:59:00','2026-10-20T12:00:00')]:
            with self.clock(before):
                self.db.execute('UPDATE quests SET frequency=? WHERE id=1',(frequency,))
                self.db.execute("INSERT OR REPLACE INTO claims VALUES (1,'10')")
                self.db.commit()
                self.ui.timing.set_policy(1,'skip')
                self.app.reset_due_quests()
                self.assertIsNotNone(self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchone())
            with self.clock(after):
                self.app.reset_due_quests()
                self.assertIsNone(self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchone())
                self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone()[0],0)

    async def test_skip_weekly_monthly_boundaries_and_one_time_rejected(self):
        for frequency,before,after in [('weekly','2026-10-25T17:59:00','2026-10-25T18:00:00'),('monthly','2026-10-31T23:59:00','2026-11-01T00:00:00')]:
            with self.clock(before):
                self.db.execute('UPDATE quests SET frequency=? WHERE id=1',(frequency,))
                self.db.execute("INSERT OR REPLACE INTO claims VALUES (1,'10')")
                self.db.commit()
                self.ui.timing.set_policy(1,'skip')
            with self.clock(after):
                self.app.reset_due_quests()
                self.assertIsNone(self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchone())
        self.db.execute("UPDATE quests SET frequency='one-time' WHERE id=1")
        self.db.commit()
        self.assertIn('no deadline',self.ui.timing.set_policy(1,'skip'))

    async def test_alternating_skip_persists_over_dst_and_downtime(self):
        with self.clock('2026-10-24T10:00:00'):
            self.ui.create_chore('Yard debris','away:saturday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Yard debris'").fetchone()[0]
            self.ui.timing.set_policy(qid,'skip')
        with self.clock('2026-11-08T10:00:00'):
            self.app.reset_due_quests()
            self.assertFalse(self.ui.ready(qid))
            self.assertTrue(self.ui.timing.state(qid)[0].startswith('2026-11-21T00:00:00-05:00'))
            from chore_timing import ChoreTiming
            loaded=ChoreTiming(vars(self.app),self.db)
            self.assertEqual(loaded.policy(qid),'skip')

    async def test_missed_policy_ui_stale_and_ownership_checks(self):
        event=Interaction()
        view=self.ui.MissedChoreView(10,1,self.ui.snapshot(1))
        self.assertFalse(await view.interaction_check(Interaction(20)))
        self.assertTrue(await view.interaction_check(event))
        self.ui.timing.set_policy(1,'skip')
        await view.children[0].callback(event)
        self.assertIn('changed',event.response.payload['content'])
        self.assertEqual(self.ui.timing.policy(1),'skip')

    async def test_day_colors_in_chore_lists_and_management_pickers(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Tuesday chore','tuesday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Tuesday chore'").fetchone()[0]
            for view in [self.ui.PersonalView(10),self.ui.WeeklyView(10),self.ui.EditChoreView(10),self.ui.RemoveChoreView(10),self.ui.ReassignView(10)]:
                picker=self.source_picker(view)
                option=next(o for o in picker.options if o.value==str(qid))
                self.assertEqual(str(option.emoji),'🟠')
                self.assertIn('Tue',option.description)
            personal=self.ui.PersonalView(10)
            self.assertIn('🟠 Tue',str(personal.embed.to_dict()))
            self.assertIn('dishwasher',self.ui.AddChoreModal(10,'tuesday').name.placeholder)
            self.assertIn('🟠',self.ui.AddChoreModal(10,'tuesday').title)
            daily_option=next(o for o in personal.children[0].options if o.value=='1')
            self.assertEqual(str(daily_option.emoji),'🟠')
            self.assertEqual(self.ui.timing.emoji('weekly'),'🤍')


    def setup_trade(self,weekly=False):
        self.ui.create_chore('Other chore','daily','7','')
        other=self.db.execute("SELECT id FROM quests WHERE name='Other chore'").fetchone()[0]
        if weekly:
            self.ui.signup(10,1,self.ui.week_key())
            self.ui.signup(20,other,self.ui.week_key())
        else:
            self.db.execute("INSERT INTO claims VALUES (1,'10')")
            self.db.execute('INSERT INTO claims VALUES (?,?)',(other,'20'))
            self.db.commit()
        return other

    async def test_my_chore_actions_and_private_inbox_are_available(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            view=self.ui.PersonalView(10,'mine',selected=1)
            labels=[c.label for c in view.children if isinstance(c,discord.ui.Button)]
            for name in ['Done','Drop','Reassign','Trade','Trade requests (0)']:
                self.assertIn(name,labels)
            for name in ['Drop','Reassign','Trade','Trade requests (0)']:
                event=Interaction()
                await next(c for c in view.children if getattr(c,'label',None)==name).callback(event)
                self.assertTrue(event.response.payload[1]['ephemeral'])

    async def test_drop_week_retains_other_weeks_history_and_points(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.ui.signup(10,1,self.ui.week_key(1))
            before=self.db.execute('SELECT * FROM quests WHERE id=1').fetchone()
            expected=self.ui.snapshot(1)
            self.assertIn('Dropped',self.ui.drop_chore(10,1,expected))
            self.assertIsNone(self.ui.weekly_owner(1))
            self.assertEqual(self.ui.weekly_owner(1,1),'10')
            self.assertEqual(before,self.db.execute('SELECT * FROM quests WHERE id=1').fetchone())
            self.assertIn('changed',self.ui.drop_chore(10,1,expected))

    async def test_drop_only_owner_and_confirm_or_cancel(self):
        with self.clock('2026-10-20T10:00:00'):
            self.setup_trade()
            expected=self.ui.snapshot(1)
            self.assertIn('no longer yours',self.ui.drop_chore(20,1,expected))
            view=self.ui.DropChoreView(10,1,expected)
            self.assertFalse(await view.interaction_check(Interaction(20)))
            event=Interaction()
            await view.children[1].callback(event)
            self.assertEqual(self.ui.owned_scope(1),('10','occurrence'))
            await view.children[0].callback(event)
            self.assertEqual(self.ui.owned_scope(1),(None,None))

    async def test_trade_proposal_waits_then_recipient_accepts_once(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.db.execute("INSERT INTO users(id,points) VALUES('10',40)")
            self.db.commit()
            before=self.db.execute('SELECT * FROM quests ORDER BY id').fetchall()
            self.assertIn('proposed',self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other)))
            self.assertEqual(self.ui.owned_scope(1),('10','occurrence'))
            self.assertIn('already waiting',self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other)))
            self.assertIn('Only the recipient',self.ui.respond_trade(10,1,'accept'))
            self.assertIn('accepted',self.ui.respond_trade(20,1,'accept'))
            self.assertEqual(self.ui.owned_scope(1),('20','occurrence'))
            self.assertEqual(self.ui.owned_scope(other),('10','occurrence'))
            self.assertEqual(before,self.db.execute('SELECT * FROM quests ORDER BY id').fetchall())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],40)
            self.assertIn('no longer pending',self.ui.respond_trade(20,1,'accept'))

    async def test_weekly_trade_keeps_next_week_and_completion_history(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade(True)
            self.ui.signup(30,1,self.ui.week_key(1))
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.assertIn('accepted',self.ui.respond_trade(20,1,'accept'))
            self.assertEqual(self.ui.weekly_owner(1),'20')
            self.assertEqual(self.ui.weekly_owner(other),'10')
            self.assertEqual(self.ui.weekly_owner(1,1),'30')

    async def test_changed_chore_and_sunday_rollover_expire_trade(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.db.execute('UPDATE quests SET points=99 WHERE id=?',(other,))
            self.db.commit()
            self.assertIn('expired',self.ui.respond_trade(20,1,'accept'))
            self.assertEqual(self.ui.owned_scope(1)[0],'10')
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
        with self.clock('2026-10-25T18:00:00'):
            self.assertIn('expired',self.ui.respond_trade(20,2,'accept'))

    async def test_decline_cancel_and_away_trade_do_not_transfer(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.assertIn('declined',self.ui.respond_trade(20,1,'decline'))
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.assertIn('canceled',self.ui.respond_trade(10,2,'cancel'))
            self.db.execute("INSERT INTO alternating_members VALUES('20')")
            self.db.commit()
            self.assertNotIn('Trade proposed',self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other)))
            self.assertEqual(self.ui.owned_scope(1)[0],'10')

    async def test_trade_transaction_rolls_back_both_sides_on_failure(self):
        import sqlite3
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.db.execute(f"CREATE TRIGGER reject_swap BEFORE UPDATE ON claims WHEN NEW.quest_id={other} BEGIN SELECT RAISE(ABORT,'test failure'); END")
            self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                self.ui.respond_trade(20,1,'accept')
            self.assertEqual(self.ui.owned_scope(1)[0],'10')
            self.assertEqual(self.ui.owned_scope(other)[0],'20')
            self.assertEqual(self.db.execute('SELECT status FROM chore_trades WHERE id=1').fetchone()[0],'pending')

    async def test_trade_inbox_acceptance_private_view_and_ownership(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            inbox=self.ui.TradeInboxView(20,selected=1)
            self.assertFalse(await inbox.interaction_check(Interaction(30)))
            self.assertTrue(await inbox.interaction_check(Interaction(20)))
            event=Interaction(20)
            await next(c for c in inbox.children if getattr(c,'label',None)=='Accept trade').callback(event)
            self.assertIn('accepted',event.response.payload['content'])

    async def test_overview_chore_mode_is_alphabetical_and_identifies_owner(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            view=self.ui.ResponsibilityView(10,Interaction().guild,mode='chore')
            names=[entry[2][2] for entry in view.rendered]
            self.assertEqual(names,sorted(names,key=str.casefold))
            self.assertIn('Person 10',str(view.embed.to_dict()))
            self.assertIn('What’s being done',view.embed.title)

    async def test_overview_day_mode_separates_flexible_and_both_due_days(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Bins','days:tuesday,friday','5','')
            self.ui.create_chore('Wednesday fridge','wednesday','5','')
            view=self.ui.ResponsibilityView(10,Interaction().guild,mode='day')
            headings=[r[1] for r in view.rendered]
            self.assertIn('Every day',headings)
            self.assertIn('🤍 Any day this week',headings)
            self.assertIn('🟠 Tue · Oct 20',headings)
            self.assertIn('🟡 Wed · Oct 21',headings)
            self.assertIn('🔵 Fri · Oct 23',headings)
            self.assertEqual(sum(r[2][2]=='Bins' for r in view.rendered),2)
            self.assertLess(headings.index('🟠 Tue · Oct 20'),headings.index('🔵 Fri · Oct 23'))

    async def test_overview_modes_preserved_on_week_switch_and_reset_page(self):
        with self.clock('2026-10-20T10:00:00'):
            event=Interaction()
            view=self.ui.ResponsibilityView(10,event.guild)
            await next(c for c in view.children if c.label=='By day').callback(event)
            day_view=event.result['view']
            self.assertEqual(day_view.mode,'day')
            self.assertEqual(day_view.page,0)
            await next(c for c in day_view.children if getattr(c,'label',None)=='Next week').callback(event)
            self.assertEqual(event.result['view'].mode,'day')
            self.assertEqual(event.result['view'].offset,1)
            await next(c for c in event.result['view'].children if c.label=='By chore').callback(event)
            self.assertEqual(event.result['view'].offset,1)
            self.assertEqual(event.result['view'].mode,'chore')

    async def test_overview_modes_do_not_change_ownership_or_points(self):
        with self.clock('2026-10-20T10:00:00'):
            before=list(self.db.iterdump())
            for mode in ('person','chore','day'):
                view=self.ui.ResponsibilityView(10,Interaction().guild,mode=mode)
                self.assertTrue(all(len(f.value)<=1024 for f in view.embed.fields))
            self.assertEqual(before,list(self.db.iterdump()))

    async def test_choose_day_is_in_my_and_edit_weekly_chore(self):
        with self.clock('2026-10-20T10:00:00'):
            mine=self.ui.PersonalView(10,'mine',selected=2)
            edit=self.ui.EditChoreView(20,selected=2)
            for view in [mine,edit]:
                event=Interaction(view.owner)
                await next(c for c in view.children if getattr(c,'label',None)=='Change regular day').callback(event)
                self.assertTrue(event.response.payload[1]['ephemeral'])
                self.assertIn('Choose a recurring day',event.response.payload[1]['embed'].title)

    async def test_choose_day_confirm_preserves_points_signups_and_other_details(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.db.execute("UPDATE quests SET frequency='weekly' WHERE id=1")
            self.db.execute("INSERT INTO users(id,points) VALUES('10',50)")
            self.db.commit()
            expected=self.ui.snapshot(1)
            view=self.ui.ChooseDayView(20,1,expected)
            event=Interaction(20)
            view.children[0]._values=['friday']
            await view.children[0].callback(event)
            confirm=event.response.payload['view']
            self.assertIn('🔵 Friday',str(confirm.embed.to_dict()))
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=1').fetchone()[0],'weekly')
            await next(c for c in confirm.children if getattr(c,'label',None)=='Save day').callback(event)
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=1').fetchone()[0],'friday')
            self.assertEqual(self.ui.weekly_owner(1),'10')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],50)
            self.assertEqual(self.db.execute('SELECT name,points FROM quests WHERE id=1').fetchone(),('Fill dishwasher',5))

    async def test_choose_day_rejects_stale_forms_and_cancel_is_noop(self):
        with self.clock('2026-10-20T10:00:00'):
            view=self.ui.ChooseDayView(10,2,self.ui.snapshot(2),'monday')
            self.assertFalse(await view.interaction_check(Interaction(20)))
            before=self.ui.snapshot(2)
            event=Interaction()
            await next(c for c in view.children if getattr(c,'label',None)=='Cancel').callback(event)
            self.assertEqual(before,self.ui.snapshot(2))
            self.db.execute("UPDATE quests SET notes='changed' WHERE id=2")
            self.db.commit()
            await next(c for c in view.children if getattr(c,'label',None)=='Save day').callback(event)
            self.assertIn('changed',event.response.payload['content'])
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=2').fetchone()[0],'weekly')

    async def test_home_exception_overrides_away_and_expires_inclusive(self):
        self.db.execute("INSERT INTO alternating_members VALUES('10')")
        self.db.commit()
        self.assertIn('Saved',self.ui.attendance.add(10,'2026-10-20','2026-10-21','home','Traded days'))
        for stamp,expected in [('2026-10-19T23:59:59',False),('2026-10-20T00:00:00',True),('2026-10-21T23:59:59',True),('2026-10-22T00:00:00',False),('2026-10-25T18:00:00',True)]:
            with self.clock(stamp):
                self.assertEqual(self.ui.available(10),expected,stamp)

    async def test_away_exception_blocks_claim_but_allows_done_and_preserves_existing_owners(self):
        with self.clock('2026-10-26T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.db.execute("INSERT INTO claims VALUES(2,'10')")
            self.db.execute("INSERT INTO users(id,points) VALUES('10',50)")
            self.db.commit()
            self.ui.attendance.add(10,'2026-10-26','2026-10-28','away','Trip')
            self.app.reset_due_quests()
            self.assertFalse(self.ui.available(10))
            self.assertEqual(self.ui.weekly_owner(1),'10')
            self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=2').fetchone()[0],'10')
            messages=[]
            async def send(message):
                messages.append(message)
            event=Interaction()
            ctx=SimpleNamespace(author=event.user,guild=event.guild,send=send)
            await self.app.bot.get_command('done').callback(ctx,1)
            self.assertIn('completed',messages[-1])
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],55)
            self.assertIn('Paused while away',self.ui.coverage_warning(1,10))

    async def test_partial_week_signup_matches_actual_due_day(self):
        self.db.execute("INSERT INTO alternating_members VALUES('10')")
        self.db.commit()
        self.ui.attendance.add(10,'2026-10-20','2026-10-21','home')
        with self.clock('2026-10-19T10:00:00'):
            self.assertEqual(self.ui.week_status(10),'partial')
            self.ui.create_chore('Tuesday pickup','tuesday','5','')
            good=self.db.execute("SELECT id FROM quests WHERE name='Tuesday pickup'").fetchone()[0]
            self.ui.create_chore('Friday pickup','friday','5','')
            bad=self.db.execute("SELECT id FROM quests WHERE name='Friday pickup'").fetchone()[0]
            self.assertIn('signed up',self.ui.signup(10,good,self.ui.week_key()))
            self.assertIn('away on a scheduled',self.ui.signup(10,bad,self.ui.week_key()))
            self.assertIn('Paused while away',self.ui.signup(10,1,self.ui.week_key()))

    async def test_exception_overlap_duplicate_and_invalid_dates_are_rejected(self):
        a=self.ui.attendance
        self.assertIn('Saved',a.add(10,'2026-10-20','2026-10-22','away'))
        self.assertIn('already saved',a.add(10,'2026-10-20','2026-10-22','away'))
        self.assertIn('overlap',a.add(10,'2026-10-21','2026-10-23','home'))
        self.assertIn('Use dates',a.add(10,'2026-02-30','2026-03-01','home'))
        self.assertIn('date range',a.add(10,'2026-10-23','2026-10-20','home'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM availability_exceptions').fetchone()[0],1)

    async def test_exception_sunday_handoff_dst_and_separate_people(self):
        self.db.execute("INSERT INTO alternating_members VALUES('10')")
        self.db.execute("INSERT INTO alternating_members VALUES('20')")
        self.db.commit()
        self.ui.attendance.add(10,'2026-11-01','2026-11-01','home')
        with self.clock('2026-11-01T18:01:00'):
            self.assertTrue(self.ui.available(10))
            self.assertFalse(self.ui.available(20))
        with self.clock('2026-11-02T00:00:00'):
            self.assertFalse(self.ui.available(10))

    async def test_attendance_modal_private_save_and_coverage_notice(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            modal=self.ui.AttendanceModal(20,10,'Kas','away')
            modal.start._value='2026-10-20'
            modal.end._value='2026-10-21'
            modal.note._value='Trip'
            event=Interaction(20)
            await modal.on_submit(event)
            self.assertTrue(event.response.payload[1]['ephemeral'])
            self.assertIn('Responsibilities to review',event.response.payload[0][0])
            self.assertEqual(self.ui.weekly_owner(1),'10')

    async def test_attendance_ui_cancel_restores_rotation_without_deleting_record(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.attendance.add(10,'2026-10-20','2026-10-21','away')
            view=self.ui.AttendanceView(20,10,'Kas',selected=1)
            self.assertFalse(await view.interaction_check(Interaction(30)))
            event=Interaction(20)
            self.assertTrue(await view.interaction_check(event))
            await next(c for c in view.children if getattr(c,'label',None)=='Confirm cancel exception').callback(event)
            self.assertTrue(self.ui.available(10))
            self.assertEqual(self.db.execute('SELECT active FROM availability_exceptions WHERE id=1').fetchone()[0],0)

    async def test_attendance_button_private_and_rejects_bot(self):
        event=Interaction()
        button=next(c for c in self.ui.Launcher().children if c.label=='Who’s home?')
        await button.callback(event)
        self.assertTrue(event.response.payload[1]['ephemeral'])
        view=event.response.payload[1]['view']
        view.children[0]._values=[SimpleNamespace(id=99,bot=True,guild=SimpleNamespace(id=1))]
        await view.children[0].callback(event)
        self.assertIn('not bots',event.response.payload[0][0])

    async def test_attendance_change_invalidates_pending_trade(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            self.ui.propose_trade(10,1,other,self.ui.trade_snapshot(1),self.ui.trade_snapshot(other))
            self.ui.attendance.add(20,'2026-10-21','2026-10-22','away')
            self.assertIn('expired',self.ui.respond_trade(20,1,'accept'))
            self.assertEqual(self.ui.owned_scope(1)[0],'10')

    async def test_coverage_warnings_in_overview_and_weekly_views(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.ui.attendance.add(10,'2026-10-21','2026-10-22','away')
            view=self.ui.ResponsibilityView(10,Interaction().guild)
            self.assertIn('Paused while away',str(view.embed.to_dict()))
            weekly=self.ui.WeeklyView(10)
            self.assertIn('Partly home',weekly.embed.description)
            self.assertIn('Away',str(weekly.embed.to_dict()))

    async def test_current_week_signup_requires_a_remaining_home_day(self):
        self.ui.attendance.add(10,'2026-10-21','2026-10-25','away')
        with self.clock('2026-10-22T10:00:00'):
            self.assertEqual(self.ui.week_status(10),'partial')
            self.assertFalse(self.ui.can_take_week(10,1,0))
            self.assertNotIn('signed up',self.ui.signup(10,1,self.ui.week_key()))

    async def test_home_exception_account_state_persists_and_reassign_honors_due_day(self):
        import sqlite3
        self.db.execute("INSERT INTO alternating_members VALUES('20')")
        self.db.commit()
        self.ui.attendance.add(20,'2026-10-20','2026-10-20','home')
        with self.clock('2026-10-19T10:00:00'):
            self.ui.create_chore('Tuesday task','tuesday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Tuesday task'").fetchone()[0]
            self.assertIn('reassigned',self.ui.reassign(qid,20,'week0',self.ui.reassign_snapshot(qid)))
            other=sqlite3.connect(Path(self.temp.name)/'sprig.db')
            self.assertEqual(other.execute('SELECT state,start_date,end_date FROM availability_exceptions WHERE user_id=?',('20',)).fetchone(),('home','2026-10-20','2026-10-20'))
            other.close()

    def assert_screen_limits(self,view):
        self.assertLessEqual(len(view.children),25)
        for row in range(5):
            width=sum(5 if isinstance(item,(discord.ui.Select,discord.ui.UserSelect)) else 1 for item in view.children if item.row==row)
            self.assertLessEqual(width,5)
        if hasattr(view,'embed'):
            embed=view.embed
            self.assertLessEqual(len(embed),6000)
            self.assertLessEqual(len(embed.fields),25)
            for field in embed.fields:
                self.assertLessEqual(len(field.value),1024)
                self.assertLessEqual(len(field.name),256)

    async def test_audited_screens_have_dashboard_and_respect_discord_limits(self):
        with self.clock('2026-10-20T10:00:00'):
            other=self.setup_trade()
            for index in range(45):
                self.ui.create_chore(f'{index:02d} Long chore '+('x'*65),'weekly','5','n'*900)
            views=[self.ui.PersonalView(10),self.ui.PersonalView(10,'mine',selected=1),self.ui.WeeklyView(10,selected=1),self.ui.ReassignView(10,qid=1,scope='week0',expected=self.ui.reassign_snapshot(1)),self.ui.EditChoreView(10),self.ui.RemoveChoreView(10),self.ui.AttendanceView(10,10,'Kas'),self.ui.TradeOfferView(10,1),self.ui.TradeInboxView(10),self.ui.ChooseDayView(10,2,self.ui.snapshot(2)),self.ui.MissedChoreView(10,1,self.ui.snapshot(1))]
            for mode in ('person','chore','day'):
                views.append(self.ui.ResponsibilityView(10,Interaction().guild,mode=mode))
            for view in views:
                self.assertIn('Dashboard',[getattr(c,'label',None) for c in view.children],type(view).__name__)
                self.assert_screen_limits(view)

    async def test_my_chore_action_and_navigation_rows_are_separate_on_middle_page(self):
        with self.clock('2026-10-20T10:00:00'):
            for index in range(45):
                self.ui.create_chore(f'Task {index:02d}','weekly','5','')
            self.db.execute("UPDATE quests SET assigned_to='10'")
            self.db.commit()
            plain=self.ui.PersonalView(10,'mine',page=1)
            qid=plain.entries[20][0]
            view=self.ui.PersonalView(10,'mine',page=1,selected=qid)
            rows={getattr(c,'label',None):c.row for c in view.children if isinstance(c,discord.ui.Button)}
            self.assertTrue(all(rows[label]==1 for label in ['Done','Drop','Reassign','Trade']))
            self.assertEqual(rows['Change regular day'],2)
            self.assertEqual(rows['Back to list'],3)
            self.assertNotIn('My chores',rows)
            self.assertEqual(rows['Previous'],4)
            self.assertEqual(rows['Dashboard'],4)
            self.assert_screen_limits(view)

    async def test_selected_chore_remains_highlighted_in_lists(self):
        with self.clock('2026-10-20T10:00:00'):
            for view in [self.ui.PersonalView(10,selected=1),self.ui.WeeklyView(10,selected=1),self.ui.EditChoreView(10,selected=1),self.ui.RemoveChoreView(10,selected=1)]:
                picker=self.source_picker(view)
                self.assertTrue(next(option for option in picker.options if option.value=='1').default)


    async def test_away_mine_list_keeps_saved_work_available_for_done(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away')
            view=self.ui.PersonalView(10,'mine',selected=2)
            self.assertIn("You're away today",str(view.embed.to_dict()))
            self.assertTrue(view.entries)
            self.assertTrue(any(getattr(c,'label',None)=='Done' for c in view.children))
            self.assertNotIn('All clear',str(view.embed.to_dict()))

    async def test_dashboard_back_navigation_never_changes_data(self):
        event=Interaction()
        view=self.ui.PersonalView(10)
        before=[line for line in self.db.iterdump() if 'workspace_' not in line]
        await next(c for c in view.children if getattr(c,'label',None)=='Dashboard').callback(event)
        self.assertIsInstance(event.response.payload['view'],self.ui.workspace.Chores)
        self.assertEqual(event.response.payload['embed'].title,'Chores')
        self.assertEqual(before,[line for line in self.db.iterdump() if 'workspace_' not in line])

    async def test_help_topics_are_short_private_and_navigable(self):
        event=Interaction()
        view=self.ui.HelpView(10)
        self.assertLess(len(view.embed),1800)
        picker=view.children[0]
        for option in picker.options:
            picker._values=[option.value]
            await picker.callback(event)
            topic=event.response.payload['view']
            self.assertLess(len(topic.embed),1800)
            self.assertIn('Dashboard',[getattr(c,'label',None) for c in topic.children])
        self.assertFalse(await view.interaction_check(Interaction(20)))

    async def test_completed_weekly_day_preview_uses_actual_next_occurrence(self):
        with self.clock('2026-10-20T12:00:00'):
            self.db.execute("UPDATE quests SET completed=1,last_completed='2026-10-20T10:00:00-04:00' WHERE id=2")
            self.db.commit()
            view=self.ui.ChooseDayView(10,2,self.ui.snapshot(2),'tuesday')
            self.assertIn('Oct 27',str(view.embed.to_dict()))

    async def test_missed_setting_identifies_current_choice_and_disables_impossible_skip(self):
        view=self.ui.MissedChoreView(10,1,self.ui.snapshot(1))
        self.assertIn('Current: Keep overdue',view.embed.description)
        self.db.execute("UPDATE quests SET frequency='one-time' WHERE id=1")
        self.db.commit()
        one_time=self.ui.MissedChoreView(10,1,self.ui.snapshot(1))
        self.assertTrue(next(c for c in one_time.children if getattr(c,'label',None)=='Skip if missed').disabled)
        self.assert_screen_limits(one_time)

    async def test_active_tab_and_clean_completion_notice(self):
        with self.clock('2026-10-20T10:00:00'):
            view=self.ui.PersonalView(10)
            self.assertNotIn('Open chores',[getattr(c,'label',None) for c in view.children])
            event=Interaction()
            await self.ui.PersonalView(10,selected=1).act(event,'claim')
            self.assertIn('Added to My chores',event.response.payload['embed'].description)
            await self.ui.PersonalView(10,'mine',selected=1).act(event,'done')
            self.assertIn('+5 points',event.response.payload['embed'].description)
            self.assertNotIn('quest #',event.response.payload['embed'].description)

    async def test_feedback_preserves_points_schedule_and_ownership(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            self.db.execute("INSERT INTO users(id,points) VALUES('10',50)")
            self.db.commit()
            before=self.db.execute('SELECT * FROM quests ORDER BY id').fetchall()
            result=self.ui.save_feedback(1,10,'Kas','Takes longer than expected','Friday afternoon','8','review-one',self.ui.feedback_context(1))
            self.assertIn('Feedback saved',result)
            self.assertEqual(before,self.db.execute('SELECT * FROM quests ORDER BY id').fetchall())
            self.assertEqual(self.ui.weekly_owner(1),'10')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],50)
            self.assertEqual(self.db.execute('SELECT comment,timing,suggested_points FROM chore_feedback').fetchone(),('Takes longer than expected','Friday afternoon',8))

    async def test_feedback_latest_vote_per_person_and_retry_deduplication(self):
        context=self.ui.feedback_context(1)
        self.ui.save_feedback(1,10,'Kas','','','3','vote-a',context)
        self.assertIn('already saved',self.ui.save_feedback(1,10,'Kas','','','3','vote-a',context))
        self.ui.save_feedback(1,10,'Kas','Changed my mind','','8','vote-b',context)
        self.ui.save_feedback(1,20,'Zel','','','0','vote-c',context)
        self.assertEqual(self.ui.feedback_votes(1),[('10','Kas',8),('20','Zel',0)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM chore_feedback').fetchone()[0],3)

    async def test_feedback_invalid_inputs_do_not_write_and_comments_need_no_vote(self):
        context=self.ui.feedback_context(1)
        for points in ('-1','3.5','lots','1000001'):
            self.ui.save_feedback(1,10,'Kas','Idea','',points,'bad-'+points,context)
        self.assertIn('Add a comment',self.ui.save_feedback(1,10,'Kas','','','','empty',context))
        self.assertEqual(self.db.execute('SELECT count(*) FROM chore_feedback').fetchone()[0],0)
        self.assertIn('saved',self.ui.save_feedback(1,10,'Kas','','Thursday evening','','timing',context))
        self.assertEqual(self.ui.feedback_votes(1),[])

    async def test_feedback_modal_permissions_private_and_original_context(self):
        modal=self.ui.FeedbackModal(10,1,'13')
        modal.comment._value='Needs clearer instructions'
        modal.timing._value=''
        modal.points._value='13'
        other=Interaction(20)
        await modal.on_submit(other)
        self.assertEqual(self.db.execute('SELECT count(*) FROM chore_feedback').fetchone()[0],0)
        self.db.execute("UPDATE quests SET name='New dishwasher name',points=8 WHERE id=1")
        self.db.commit()
        event=Interaction()
        await modal.on_submit(event)
        self.assertTrue(event.response.payload[1]['ephemeral'])
        import json
        context=json.loads(self.db.execute('SELECT context FROM chore_feedback').fetchone()[0])
        self.assertEqual((context[0],context[2]),('Fill dishwasher',5))
        self.assertEqual(self.db.execute('SELECT points FROM quests WHERE id=1').fetchone()[0],8)

    async def test_feedback_buttons_on_all_chore_entry_points(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            for view in [self.ui.PersonalView(10,'mine',selected=1),self.ui.WeeklyView(10,selected=1),self.ui.EditChoreView(20,selected=1)]:
                event=Interaction(view.owner)
                await next(c for c in view.children if getattr(c,'label',None)=='Chore review').callback(event)
                self.assertTrue(event.response.payload[1]['ephemeral'])
                self.assertIsInstance(event.response.payload[1]['view'],self.ui.FeedbackView)

    async def test_feedback_reviewed_history_pagination_full_text_and_limits(self):
        context=self.ui.feedback_context(1)
        for number in range(8):
            self.ui.save_feedback(1,10,'Kas','*'*1000,'x'*200,'8','long-'+str(number),context)
        view=self.ui.FeedbackView(301104023405199361,1,selected=8)
        self.assert_screen_limits(view)
        event=Interaction(301104023405199361)
        self.assertFalse(await view.interaction_check(Interaction(30)))
        await next(c for c in view.children if getattr(c,'label',None)=='Resolve review').callback(event)
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback WHERE id=8').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM chore_feedback').fetchone()[0],8)
        all_view=self.ui.FeedbackView(301104023405199361,1,all_reviews=True,selected=8)
        self.assertIn('Reviewed',str(all_view.embed.to_dict()))
        self.assert_screen_limits(all_view)
        self.assertIn('Next',[getattr(c,'label',None) for c in self.ui.FeedbackView(301104023405199361,1).children])

    async def test_feedback_rejects_archived_chore_and_score_picker_is_optional(self):
        view=self.ui.FeedbackView(10,1)
        picker=self.source_picker(view)
        picker._values=['5']
        event=Interaction()
        await picker.callback(event)
        self.assertEqual(event.response.payload.points.default,'5')
        self.db.execute("INSERT INTO archived_chores VALUES(1,'10','test')")
        self.db.commit()
        self.assertIn('no longer',self.ui.save_feedback(1,10,'Kas','Idea','','5','archived',self.ui.feedback_context(1)))
        self.assertEqual(self.db.execute('SELECT count(*) FROM chore_feedback').fetchone()[0],0)


    async def test_chore_lists_do_not_repeat_the_current_list_name_as_a_button(self):
        for mode,current,other in [('mine','My chores','Open chores'),('open','Open chores','My chores')]:
            view=self.ui.PersonalView(10,mode)
            buttons={c.label:c for c in view.children if isinstance(c,discord.ui.Button)}
            self.assertNotIn(current,buttons)
            self.assertIn(other,buttons)
            self.assertIn('Dashboard',buttons)
            self.assertIn('Refresh',buttons)
            self.assertNotIn('Back to list',buttons)

    async def test_selected_chore_back_to_list_stays_in_the_same_list(self):
        event=Interaction()
        view=self.ui.PersonalView(10,'mine',selected=2)
        self.assertNotIn('My chores',[getattr(c,'label',None) for c in view.children])
        await next(c for c in view.children if getattr(c,'label',None)=='Back to list').callback(event)
        self.assertFalse(event.response.acknowledged)
        self.assertIsNone(event.result)
        self.assertEqual(event.response.payload['view'].mode,'mine')
        self.assertIsNone(event.response.payload['view'].selected)
        self.assertNotIn('Back to list',[getattr(c,'label',None) for c in event.response.payload['view'].children])

    async def test_stale_done_click_does_not_claim_another_points_award(self):
        with self.clock('2026-10-20T10:00:00'):
            first=self.ui.PersonalView(10,'mine',selected=2)
            stale=self.ui.PersonalView(10,'mine',selected=2)
            await first.act(Interaction(),'done')
            event=Interaction()
            await stale.act(event,'done')
            self.assertIn('changed',event.response.payload['embed'].description)
            self.assertNotIn('+10 points',event.response.payload['embed'].description)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone()[0],10)

    async def test_weekly_monthly_dots_are_distinct_from_weekday_colors(self):
        from chore_timing import DAY_COLORS,DAY_LEGEND
        for frequency,dot in [('weekly','🤍'),('monthly','🟫')]:
            self.assertNotIn(dot,DAY_COLORS.values())
            self.assertIn(dot,self.ui.timing.compact_label(frequency))
            self.assertIn(dot,self.ui.timing.label(frequency))
            self.assertEqual(self.ui.timing.emoji(frequency),dot)
            self.assertIn(dot,DAY_LEGEND)
        menu=self.ui.AddChoreMenu(10)
        options=menu.children[0].options
        self.assertEqual(str(next(o for o in options if o.value=='weekly').emoji),'🤍')
        self.assertEqual(str(next(o for o in options if o.value=='monthly').emoji),'🟫')

    async def test_feedback_dm_targets_owner_once_and_contains_full_review(self):
        context=self.ui.feedback_context(1)
        self.ui.save_feedback(1,10,'Kas','Needs instructions','Friday','8','dm-once',context)
        await self.ui.notify_feedback('dm-once')
        await self.ui.notify_feedback('dm-once')
        self.app.bot.get_user.assert_called_once_with(301104023405199361)
        self.dm.send.assert_awaited_once()
        embed=self.dm.send.call_args.kwargs['embed']
        text=str(embed.to_dict())
        for value in ['Kas','Needs instructions','Friday','8','Fill dishwasher']:
            self.assertIn(value,text)
        self.assertEqual(self.db.execute('SELECT status FROM feedback_notifications').fetchone(),('sent',))

    async def test_blocked_dm_preserves_inbox_without_retrying(self):
        self.ui.save_feedback(1,10,'Kas','Idea','','','dm-blocked',self.ui.feedback_context(1))
        self.dm.send.side_effect=RuntimeError('blocked')
        await self.ui.notify_feedback('dm-blocked')
        await self.ui.notify_feedback('dm-blocked')
        self.dm.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM feedback_notifications').fetchone(),('failed_or_uncertain',))
        view=self.ui.ReviewInbox(301104023405199361)
        self.assertIn('Fill dishwasher',str(view.embed.to_dict()))
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback').fetchone(),(0,))

    async def test_owner_inbox_permissions_pagination_and_reviewed_history(self):
        for i in range(8):
            self.db.execute("INSERT INTO quests(name) VALUES (?)",(f'Review task {i}',))
            qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
            self.ui.save_feedback(qid,10,'Kas','Idea','','','inbox-'+str(i),self.ui.feedback_context(qid))
        view=self.ui.ReviewInbox(301104023405199361)
        self.assertEqual(len(view.embed.fields),5)
        self.assertIn('Next',[getattr(c,'label',None) for c in view.children])
        self.assertFalse(await view.interaction_check(Interaction(10)))
        self.assertTrue(await view.interaction_check(Interaction(301104023405199361)))
        self.assertFalse(self.ui.ReviewInbox(10).children[0].__class__ is discord.ui.Select)
        with self.db:
            self.db.execute('UPDATE chore_feedback SET reviewed=1')
        self.assertIn('All caught up',str(self.ui.ReviewInbox(301104023405199361).embed.to_dict()))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_feedback').fetchone()[0],8)

    async def test_review_inbox_launcher_is_private_and_rejects_other_people(self):
        self.assertNotIn('Review inbox',[c.label for c in self.ui.Launcher().children])
        self.assertFalse(any(c.label.startswith('Review inbox') for c in self.ui.workspace.Dashboard(10).children))
        view=self.ui.workspace.Dashboard(301104023405199361)
        button=next(c for c in view.children if c.label.startswith('Review inbox'))
        event=Interaction(301104023405199361)
        await button.callback(event)
        self.assertIsInstance(event.response.payload['view'],self.ui.workspace.Inbox)
        self.assertFalse(await event.response.payload['view'].interaction_check(Interaction(10)))

    async def test_workspace_personal_upcoming_includes_future_responsibilities(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Friday laundry','friday','5','Bedroom')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Friday laundry'").fetchone()[0]
            self.db.execute('UPDATE quests SET assigned_to=? WHERE id=?',('10',qid));self.db.commit()
            self.assertNotIn(qid,[r[0] for r in self.ui.workspace.Browse(10,'mine').entries])
            self.assertIn(qid,[r[0] for r in self.ui.workspace.Browse(10,'mine',tab='upcoming').entries])
            self.assertIn(qid,[r[0] for r in self.ui.workspace.Browse(10,'mine',tab='week').entries])
            card=self.ui.workspace.Card(10,qid)
            self.assertNotIn('Done',[getattr(c,'label',None) for c in card.children])

    async def test_workspace_next_week_reservations_visible_before_due(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key(1))
            self.assertIn(1,[r[0] for r in self.ui.workspace.Browse(10,'mine',tab='next').entries])
            self.assertIn(1,[r[0] for r in self.ui.workspace.Browse(10,'mine',tab='upcoming').entries])
            self.assertIn('Next week',self.ui.workspace.Browse(10,'mine',tab='next').embed.description)

    async def test_workspace_chore_card_claim_done_and_safe_history(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace
            first=w.Card(10,1);event=Interaction()
            await self.claim_once(first,event)
            claimed=(event.result or event.response.payload)['view'];self.assertIsInstance(claimed,w.Card)
            second=Interaction();await next(c for c in claimed.children if getattr(c,'label',None)=='Done').callback(second)
            self.assertEqual(self.db.execute('SELECT points FROM users WHERE id=?',('10',)).fetchone(),(5,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            result=self.ui.undo_completion(10,1)
            self.assertIn('undone',result)
            self.assertEqual(self.db.execute('SELECT points FROM users WHERE id=?',('10',)).fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone(),('10',))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(0,))
            self.assertNotIn('undone.',self.ui.undo_completion(10,1))


    async def test_history_undo_rejects_other_user_changed_points_and_rollover(self):
        with self.clock('2026-10-20T10:00:00'):
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            self.assertIn('no longer',self.ui.undo_completion(20,1))
            self.db.execute("UPDATE users SET points=points+10 WHERE id='10'");self.db.commit()
            self.assertIn('changed',self.ui.undo_completion(10,1))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(15,))
        with self.clock('2026-10-21T10:00:00'):
            self.assertIn('changed',self.ui.undo_completion(10,1))

    async def test_history_undo_most_recent_and_streak_preserved(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO users VALUES('10',40,3,'2026-10-19T10:00:00-04:00')");self.db.commit()
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            await self.ui.PersonalView(10,'mine',selected=2).act(Interaction(),'done')
            self.assertIn('most recent',self.ui.undo_completion(10,1))
            self.assertIn('undone',self.ui.undo_completion(10,2))
            self.assertIn('undone',self.ui.undo_completion(10,1))
            self.assertEqual(self.db.execute("SELECT points,streak,last_completed FROM users WHERE id='10'").fetchone(),(40,3,'2026-10-19T10:00:00-04:00'))

    async def test_history_write_failure_rolls_back_award_and_completion(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO users(id,points) VALUES('10',12)")
            self.db.execute("INSERT INTO claims VALUES(1,'10')")
            self.db.execute("CREATE TRIGGER reject_history BEFORE INSERT ON completion_log BEGIN SELECT RAISE(ABORT,'simulated disk error'); END;");self.db.commit()
            with self.assertRaises(Exception):await self.app.bot.get_command('done').callback(SimpleNamespace(author=SimpleNamespace(id=10,display_name='Kas'),send=AsyncMock()),1)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(12,))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone(),('10',))

    async def test_workspace_search_room_person_and_unclaimed_filters(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Sweep kitchen','daily','5','Under table','Kitchen')
            w=self.ui.workspace
            self.assertEqual([r[1] for r in w.Browse(10,'household',tab='all',query='under table').entries],['Sweep kitchen'])
            self.assertEqual([r[1] for r in w.Browse(10,'household',tab='all',room='Kitchen').entries],['Sweep kitchen'])
            self.assertEqual([r[0] for r in w.Browse(10,'household',tab='all',person_id=10).entries],[2])
            self.assertNotIn(2,[r[0] for r in w.Browse(10,'household',tab='all',unclaimed=True).entries])
            self.assertEqual(self.db.execute('SELECT category FROM quests WHERE id=2').fetchone(),('general',))

    async def test_workspace_household_chore_selection_opens_same_card(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=w.Browse(10,'household',tab='all');event=Interaction()
            picker=self.source_picker(view);picker._values=['1']
            await picker.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Card)
            self.assertEqual(event.response.payload['view'].qid,1)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Browse)
            self.assertEqual(event.response.payload['view'].state['area'],'household')


    async def test_workspace_browse_preferences_remembered_per_person(self):
        w=self.ui.workspace
        w.Browse(10,'household',tab='all',group='person',query='bath')
        event=Interaction();await next(c for c in w.Dashboard(10).children if c.label=='Household chores').callback(event)
        self.assertEqual(event.response.payload['view'].state['query'],'bath')
        self.assertNotIn((20,'household'),w.memory)

    async def test_workspace_context_edit_replaces_current_private_message(self):
        view=self.ui.workspace.adapt(self.ui.EditChoreView(10,selected=1),10,lambda:self.ui.workspace.Card(10,1))
        event=Interaction()
        await next(c for c in view.children if getattr(c,'label',None)=='Change schedule').callback(event)
        self.assertIsInstance(event.response.payload,dict)
        self.assertIsInstance(event.response.payload['view'],self.ui.AddChoreMenu)
        self.assertIn('Back',[getattr(c,'label',None) for c in event.response.payload['view'].children])

    async def test_workspace_review_only_owner_can_resolve(self):
        context=self.ui.feedback_context(1);self.ui.save_feedback(1,10,'Kas','Need more time','','8','owner-only',context)
        nonowner=self.ui.FeedbackView(10,1,selected=1)
        self.assertNotIn('Resolve review',[getattr(c,'label',None) for c in nonowner.children])
        self.assertFalse(await self.ui.workspace.Inbox(10).interaction_check(Interaction(10)))
        owner=self.ui.workspace.Inbox(301104023405199361);event=Interaction(301104023405199361)
        await next(c for c in owner.children if getattr(c,'label',None)=='Resolve and next').callback(event)
        self.assertEqual(self.db.execute('SELECT reviewed FROM chore_feedback').fetchone(),(1,))
        self.assertIn('All caught up',event.response.payload['embed'].description)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_feedback').fetchone(),(1,))

    async def test_workspace_owner_tools_hidden_from_other_people(self):
        w=self.ui.workspace
        labels=lambda v:[c.label for c in v.children if isinstance(c,discord.ui.Button)]
        self.assertFalse(any(l.startswith('Review inbox') for l in labels(w.Dashboard(10))))
        self.assertTrue(any(l.startswith('Review inbox') for l in labels(w.Dashboard(301104023405199361))))
        self.assertNotIn('Household setup',labels(w.Dashboard(10,Interaction().guild)))

    async def test_workspace_multi_person_trip_preview_and_edit_keeps_history(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;first=w.parse_date('today');last=w.parse_date('tomorrow')
            self.assertIn('Saved',w.save_trip(['10','20'],first,last,'away','Trip'))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_exceptions WHERE active=1').fetchone(),(2,))
            record=self.db.execute('SELECT id,user_id,start_date,end_date,state,note,active FROM availability_exceptions WHERE user_id=?',('10',)).fetchone()
            self.assertIn('Saved',w.save_trip(['10'],first,last+timedelta(days=1),'away','Longer trip',record[0],record))
            self.assertEqual(self.db.execute('SELECT active FROM availability_exceptions WHERE id=?',(record[0],)).fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_exceptions').fetchone(),(3,))
            self.assertIn('changed',w.save_trip(['10'],first,last,'home','stale',record[0],record))

    async def test_workspace_trip_overlap_rolls_back_entire_group(self):
        w=self.ui.workspace;first=w.parse_date('2026-10-24');last=w.parse_date('2026-10-26')
        w.save_trip(['20'],first,last,'away','Existing')
        self.assertIn('overlap',w.save_trip(['10','20'],first,last,'home','New'))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM availability_exceptions WHERE user_id='10'").fetchone(),(0,))
        self.assertIn('already saved',w.save_trip(['20'],first,last,'away','Existing'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_exceptions').fetchone(),(1,))

    async def test_workspace_trip_modal_preview_does_not_save_before_confirmation(self):
        w=self.ui.workspace;modal=w.TripModal(10,['10','20'],'away',lambda:w.Trips(10))
        modal.first._value='2026-10-24';modal.last._value='2026-10-26';modal.note._value='Trip'
        event=Interaction();await modal.on_submit(event)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_exceptions').fetchone(),(0,))
        confirmation=event.response.payload['view']
        await next(c for c in confirmation.children if getattr(c,'label',None)=='Confirm').callback(event)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_exceptions').fetchone(),(2,))

    async def test_repeating_pm_signup_does_not_conflict_with_current_am_single_claim(self):
        r=self.ui.repeating
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1")
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            self.assertIn('saved',r.save(20,1,[0],['pm'],r.snapshot(1)))
            self.assertEqual(self.ui.workspace.ownership(1),('10','occurrence'))
            self.assertEqual(r.slots(1),[(0,'pm','20')])

    async def test_buttons_only_long_names_point_values_and_choices_fit_label_limits(self):
        w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute("UPDATE quests SET name=?,frequency='twice-daily',points=1000000 WHERE id=1",('x'*150,));self.db.commit()
            source=w.Browse(10,'pickup');panel=w.render(source)
            self.assertTrue(self.chore_button_rows(panel))
            for button in panel.walk_children():
                if isinstance(button,discord.ui.Button):self.assertLessEqual(len(button.label or ''),80)
            selector=discord.ui.Select(options=[discord.SelectOption(label='x'*100,value='a')])
            selector.callback=AsyncMock()
            choices=w.render(w.ButtonChoices(source,selector))
            self.assertTrue(any(getattr(c,'label',None)=='x'*80 for c in choices.walk_children()))
            choices.to_components()

    async def test_buttons_only_real_claim_name_skip_flow_and_private_actions(self):
        w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            panel=w.render(w.Browse(10,'pickup'));row=self.chore_button_rows(panel)[0]
            self.assertIn('Fill dishwasher',row.children[0].label)
            self.assertEqual([c.label for c in row.children[1:]],['Claim','Skip'])
            event=Interaction();await row.children[0].callback(event)
            self.assertEqual(event.response.payload['view'].qid,1)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            event=Interaction();await row.children[1].callback(event)
            menu=event.response.wire_payload['view']
            self.assertTrue(all(menu.page_spec.native_choices or hasattr(c,'_sprig_menu_actions') for c in menu.walk_children() if isinstance(c,(discord.ui.Select,discord.ui.UserSelect))))
            self.assertIsInstance(menu.source,w.Card)
            self.assertEqual(w.ownership(1),('10','occurrence'))
            panel=w.render(w.Browse(10,'mine'));row=next(row for row in self.chore_button_rows(panel) if 'Fill dishwasher' in row.children[0].label)
            self.assertEqual(row.children[1].label,'Done')
            event=Interaction();await row.children[2].callback(event)
            self.assertFalse(self.ui.ready(1));self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_buttons_only_choice_buttons_apply_multiselect_and_real_schedule_flow(self):
        w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            panel=w.render(w.Card(10,1));event=Interaction()
            await self.activate(panel,'Sign-up schedule',event)
            view=event.response.wire_payload['view']
            for label in ('Mon',):
                button=next(c for c in view.walk_children() if getattr(c,'label',None)==label)
                event=Interaction();await button.callback(event);view=event.response.wire_payload['view']
            event=Interaction();await next(c for c in view.walk_children() if getattr(c,'label',None)=='Save repeating days').callback(event)
            self.assertIsInstance(self.rendered(event).source,w.Repeating)
            self.assertEqual(self.ui.repeating.slots(1),[(0,'day','10')])
            source=w.View(10);source.embed=discord.Embed(title='Test many choices')
            picker=discord.ui.Select(placeholder='Choose days',min_values=1,max_values=2,options=[discord.SelectOption(label=f'Day {n}',value=str(n)) for n in range(20)])
            result=[]
            async def selected(i):result.extend(picker.values)
            picker.callback=selected;source.add_item(picker)
            panel=w.render(source)
            opener=next((c for c in panel.walk_children() if getattr(c,'label',None)=='Choose days'),None)
            if opener:
                event=Interaction();await opener.callback(event);panel=self.rendered(event)
            native=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select))
            self.assertEqual(native.max_values,2)
            self.assertEqual(len(native.options),20)
            native._values=['1','12'];event=Interaction()
            event.data={'component_type':3,'values':['1','12']}
            await native.callback(event)
            self.assertEqual(result,['1','12'])

    async def test_buttons_only_multi_person_search_keeps_previous_selected_members(self):
        w=self.ui.workspace;source=w.View(10);source.embed=discord.Embed(title='Choose Kas and Zel')
        picker=discord.ui.UserSelect(placeholder='People',min_values=2,max_values=2);saved=[]
        async def select(i):saved.extend(member.id for member in picker.values)
        picker.callback=select;source.add_item(picker)
        guild=SimpleNamespace(get_member=lambda uid:None,members=[])
        panel=w.render(w.ButtonChoices(source,picker,guild))
        for uid,name in ((30,'Kas'),(40,'Zel')):
            event=Interaction();event.guild=guild
            await next(c for c in panel.walk_children() if getattr(c,'label',None)=='Find a person').callback(event)
            modal=event.response.payload;modal.name._value=name
            with patch.object(self.app.bot.http,'request',new_callable=AsyncMock,return_value=[{'user':{'id':str(uid),'username':name}}]):
                event=Interaction();event.guild=guild;await modal.on_submit(event)
            panel=(event.wire_result or event.response.wire_payload)['view']
            event=Interaction();event.guild=guild
            await next(c for c in panel.walk_children() if getattr(c,'label',None)==name).callback(event)
            panel=event.response.wire_payload['view']
        self.assertTrue(any(getattr(c,'label',None)=='✓ Kas' for c in panel.walk_children()))
        event=Interaction();event.guild=guild
        await next(c for c in panel.walk_children() if getattr(c,'label',None)=='Apply selection').callback(event)
        self.assertEqual(saved,[30,40])

    async def test_buttons_only_member_search_uses_guild_results_and_filters_bots(self):
        w=self.ui.workspace;source=w.View(10);source.embed=discord.Embed(title='Choose person')
        picker=discord.ui.UserSelect(placeholder='Person');saved=[]
        async def select(i):saved.append(picker.values[0].id)
        picker.callback=select;source.add_item(picker)
        native=w.render(source)
        self.assertIn(picker,list(native.walk_children()))
        panel=w.render(w.ButtonChoices(source,picker,None));event=Interaction()
        await next(c for c in panel.walk_children() if getattr(c,'label',None)=='Find a person').callback(event)
        modal=event.response.payload;modal.name._value='zel'
        members=[{'user':{'id':'20','username':'zel','bot':False},'nick':'Zel'},{'user':{'id':'90','username':'robot','bot':True}}]
        with patch.object(self.app.bot.http,'request',new_callable=AsyncMock,return_value=members) as request:
            event=Interaction();await modal.on_submit(event)
            request.assert_awaited_once();self.assertEqual(request.call_args.kwargs['params'],{'query':'zel','limit':25})
        panel=(event.wire_result or event.response.wire_payload)['view']
        self.assertFalse(any(getattr(c,'label',None)=='robot' for c in panel.walk_children()))
        event=Interaction();await next(c for c in panel.walk_children() if getattr(c,'label',None)=='Zel').callback(event)
        self.assertEqual(saved,[20])

    async def test_buttons_only_details_and_large_pages_fit_without_selectors(self):
        w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            for n in range(12):self.ui.create_chore('Buttons '+str(n),'daily','5','One\nTwo')
            sources=[w.Browse(10,'pickup'),w.Browse(10,'mine'),w.Browse(10,'household'),w.Card(10,1),w.Guide(10),w.Manage(10),self.ui.planning.Calendar(10),self.ui.planning.Day(10,self.ui.timing.now().date()),w.Repeating(10,1),w.ClaimChoices(10,1)]
            for source in sources:
                with self.subTest(screen=type(source).__name__):
                    panel=w.render(source);panel.to_components()
                    self.assertTrue(all(isinstance(c,(discord.ui.Select,discord.ui.UserSelect)) for c in panel.walk_children() if isinstance(c,(discord.ui.Select,discord.ui.UserSelect))))
                    self.assertLessEqual(len(list(panel.walk_children())),40)
                    self.assertEqual(sum(getattr(c,'label',None)=='↻' for c in panel.walk_children()),1)
            panel=w.render(w.Card(10,1));labels=[getattr(c,'label',None) for c in self.wire_actions(panel)]
            for label in ('Reassign','Edit chore','Duplicate chore','Give feedback','Sign-up schedule'):
                self.assertIn(label,labels)

    async def test_repeating_shared_alternating_days_and_later_overlap_need_coverage(self):
        r=self.ui.repeating;a=self.ui.attendance
        self.db.execute("INSERT INTO alternating_members VALUES('10')");self.db.commit()
        with self.clock('2026-10-19T09:00:00'):
            a.set_defaults(20,['20'],'opposite',[],a.defaults_snapshot(['20']),self.ui.timing.now())
            self.assertIn('saved',r.save(10,1,[0],['day'],r.snapshot(1)))
            self.assertIn('saved',r.save(20,1,[0],['day'],r.snapshot(1)))
            self.assertEqual(r.owner(1),'20')
            a.add(10,'2026-10-19','2026-10-19','home')
            self.assertIsNone(r.owner(1))
            self.assertIn(1,[row[0][0] for row in self.ui.workspace.attention_rows()])
            self.assertEqual(len(r.slots(1)),2)


    async def test_repeating_weekdays_shared_daily_ownership_home_and_release(self):
        r=self.ui.repeating;w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            self.assertIn('saved',r.save(10,1,[0,2],['day'],r.snapshot(1)))
            self.assertIn('saved',r.save(20,1,[1,3],['day'],r.snapshot(1)))
            self.assertEqual(w.ownership(1),('10','repeating'))
            self.assertIn(1,[q[0] for q in self.ui.rows(10,'mine')])
            self.assertNotIn(1,[q[0] for q in self.ui.rows(20,'mine')])
            self.assertTrue(r.in_week(20,1))
            self.assertIn(1,[q[0] for q in w.Browse(20,'mine',tab='week').entries])
            self.assertIn('saved',self.ui.attendance.add(10,'2026-10-19','2026-10-19','away').lower())
            self.assertEqual(w.ownership(1),(None,None))
            self.assertIn(1,[q[0] for q in self.ui.rows(20,'open')])
            self.assertIn('released',r.save(10,1,[2],['day'],r.snapshot(1),True))
            self.assertEqual(r.slots(1),[(0,'day','10'),(1,'day','20'),(3,'day','20')])
        with self.clock('2026-10-20T09:00:00'):
            self.assertEqual(w.ownership(1),('20','repeating'))
        with self.clock('2026-10-26T09:00:00'):
            self.assertEqual(w.ownership(1),('10','repeating'))

    async def test_repeating_am_pm_complete_skip_and_undo_preserve_patterns(self):
        r=self.ui.repeating;w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            r.save(10,1,[0],['am'],r.snapshot(1));r.save(20,1,[0],['pm'],r.snapshot(1))
            before=r.slots(1)
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertEqual(r.slots(1),before)
            self.assertIn('undone',self.ui.undo_completion(10,1))
            self.assertEqual(w.ownership(1),('10','repeating'))
            self.assertIn('skipped',w.skip_occurrence(10,1,self.ui.snapshot(1)))
            self.assertEqual(r.slots(1),before)
        with self.clock('2026-10-19T12:00:00'):
            self.app.reset_due_quests()
            self.assertEqual(w.ownership(1),('20','repeating'))
            await self.ui.PersonalView(20,'mine',selected=1).act(Interaction(20),'done')
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='20'").fetchone(),(5,))
            self.assertEqual(r.slots(1),before)

    async def test_repeating_conflicts_stale_changes_invalid_days_and_atomic_failure(self):
        r=self.ui.repeating
        with self.clock('2026-10-19T09:00:00'):
            expected=r.snapshot(1)
            r.save(10,1,[0],['day'],expected)
            self.assertIn('changed',r.save(20,1,[1],['day'],expected))
            self.assertIn('already',r.save(20,1,[0,1],['day'],r.snapshot(1)))
            self.assertEqual(r.slots(1),[(0,'day','10')])
            for days,shifts in (([7],['day']),([True],['day']),([],['day']),([0],['am'])):
                self.assertIn('Choose',r.save(10,1,days,shifts,r.snapshot(1)))
            old=self.ui.snapshot(1)
            r.save(10,1,[0],['day'],r.snapshot(1),True)
            r.save(10,1,[0],['day'],r.snapshot(1))
            self.assertNotEqual(old,self.ui.snapshot(1))
            before=r.slots(1)
            self.db.execute("CREATE TRIGGER fail_repeating BEFORE INSERT ON repeating_signup_changes BEGIN SELECT RAISE(ABORT,'test'); END;");self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):r.save(10,1,[1,2],['day'],r.snapshot(1))
            self.assertEqual(before,r.slots(1))

    async def test_repeating_week_assignment_conflicts_and_single_coverage_priority(self):
        r=self.ui.repeating;w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            self.assertIn('Choose',r.save(10,2,[0],['day'],r.snapshot(2)))
            self.ui.signup(10,1,self.ui.week_key())
            self.assertIn('Release',r.save(10,1,[0],['day'],r.snapshot(1)))
            self.db.execute('DELETE FROM week_signups');self.db.commit()
            r.save(10,1,[0],['day'],r.snapshot(1))
            self.assertIn('repeating',self.ui.signup(20,1,self.ui.week_key()).lower())
            self.assertIn('Release',self.ui.reassign(1,20,'assignment',self.ui.reassign_snapshot(1)))
            self.assertIn('reassigned',self.ui.reassign(1,20,'occurrence',self.ui.reassign_snapshot(1)))
            self.assertEqual(w.ownership(1),('20','dated'))
            await self.ui.PersonalView(20,'mine',selected=1).act(Interaction(20),'done')
            self.assertEqual(r.slots(1),[(0,'day','10')])

    async def test_repeating_away_rotation_and_changed_usual_schedule_are_dynamic(self):
        r=self.ui.repeating;a=self.ui.attendance
        self.db.execute("INSERT INTO alternating_members VALUES('10')");self.db.commit()
        with self.clock('2026-10-19T09:00:00'):
            r.save(10,1,[0],['day'],r.snapshot(1))
            self.assertIsNone(r.owner(1))
        with self.clock('2026-10-26T09:00:00'):
            self.assertEqual(r.owner(1),'10')
            a.add(10,'2026-10-26','2026-10-26','away')
            self.assertIsNone(r.owner(1))
        with self.clock('2026-11-02T09:00:00'):
            a.set_defaults(10,['10'],'home',[],a.defaults_snapshot(['10']),self.ui.timing.now())
            self.assertEqual(r.owner(1),'10')
            self.assertEqual(r.slots(1),[(0,'day','10')])

    async def test_repeating_reminders_follow_weekdays_shifts_and_home_exceptions(self):
        r=self.ui.repeating;p=self.ui.planning
        self.db.execute("UPDATE quests SET assigned_to=NULL WHERE id=2");self.db.commit()
        with self.clock('2026-10-19T09:00:00'):
            r.save(10,1,[0,1],['day'],r.snapshot(1))
            p.save_reminders(10,True,'09:00',p.settings(10))
            await p.send_due_reminders();self.dm.send.assert_awaited_once()
        with self.clock('2026-10-20T09:00:00'):
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away')
            await p.send_due_reminders();self.assertEqual(self.dm.send.await_count,1)
        with self.clock('2026-10-21T09:00:00'):
            await p.send_due_reminders();self.assertEqual(self.dm.send.await_count,1)

    async def test_repeating_calendar_mine_and_workload_project_both_shifts(self):
        r=self.ui.repeating;p=self.ui.planning
        with self.clock('2026-10-18T19:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.execute("UPDATE quests SET assigned_to=NULL WHERE id=2");self.db.commit()
            r.save(10,1,[0],['am'],r.snapshot(1));r.save(20,1,[0],['pm'],r.snapshot(1))
            day=datetime(2026,10,19).date()
            self.assertIn(1,[q[0] for q,uid in p.project(day,20)])
            card=p.Day(10,day)
            self.assertIn('AM: <@10>',str(card.embed.to_dict()));self.assertIn('PM: <@20>',str(card.embed.to_dict()))
            report=self.ui.insights.calculate(7)
            self.assertEqual(report['people']['10']['planned'],5)
            self.assertEqual(report['people']['20']['planned'],5)
            self.ui.attendance.add(20,'2026-10-19','2026-10-19','away')
            report=self.ui.insights.calculate(7)
            self.assertEqual(report['people']['20']['planned'],0)
            self.assertEqual(report['people']['10']['planned'],5)
            self.assertFalse(any(q[0]==1 for q,uid in p.project(day,20)))


    async def test_repeating_schedule_buttons_cancel_private_recovery_and_stale_confirm(self):
        w=self.ui.workspace;r=self.ui.repeating
        with self.clock('2026-10-19T09:00:00'):
            source=w.Repeating(10,1,days=[0],selected_shifts=['day'])
            panel=w.render(source);self.assertTrue(all(isinstance(c,(discord.ui.Select,discord.ui.UserSelect)) for c in panel.walk_children() if isinstance(c,(discord.ui.Select,discord.ui.UserSelect))))
            save=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Save repeating days')
            wrong=Interaction(20);await save.callback(wrong);self.assertFalse(r.slots(1))
            event=Interaction();await next(c for c in panel.walk_children() if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertFalse(r.slots(1))
            r.save(20,1,[1],['day'],r.snapshot(1))
            event=Interaction();await save.callback(event)
            self.assertIn('changed',(event.result or event.response.payload)['content'])
            self.assertEqual(r.slots(1),[(1,'day','20')])
            restored=w.recovery.restore(10,source.recovery_context,Interaction().guild)
            self.assertEqual(restored.recovery_context['cells'],[[0,'day']])

    async def test_repeating_trades_swap_only_current_occurrences_and_persist(self):
        r=self.ui.repeating;w=self.ui.workspace
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='daily',assigned_to=NULL WHERE id=2");self.db.commit()
            r.save(10,1,[0],['day'],r.snapshot(1));r.save(20,2,[0],['day'],r.snapshot(2))
            self.assertIn('proposed',self.ui.propose_trade(10,1,2,self.ui.trade_snapshot(1),self.ui.trade_snapshot(2)))
            self.assertIn('accepted',self.ui.respond_trade(20,1,'accept'))
            self.assertEqual(w.ownership(1),('20','occurrence'));self.assertEqual(w.ownership(2),('10','occurrence'))
            self.assertEqual(r.slots(1),[(0,'day','10')]);self.assertEqual(r.slots(2),[(0,'day','20')])
            with closing(sqlite3.connect(Path(self.temp.name)/'sprig.db')) as check:
                self.assertEqual(check.execute('SELECT COUNT(*) FROM repeating_signups').fetchone(),(2,))

    async def test_repeating_schedule_edit_guard_and_split_keep_shift_signups(self):
        r=self.ui.repeating
        with self.clock('2026-10-19T09:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            r.save(10,1,[0],['am'],r.snapshot(1));r.save(20,1,[0],['pm'],r.snapshot(1))
            self.assertIn('Release repeating',self.ui.update_chore(1,'Fill dishwasher','weekly','5','',self.ui.snapshot(1)))
            self.assertIn('Split',self.ui.workspace.split_daily_shifts(1,self.ui.reassign_snapshot(1)))
            pm=self.db.execute('SELECT pm_id FROM chore_shift_splits WHERE original_id=1').fetchone()[0]
            self.assertEqual(r.slots(1),[(0,'am','10')]);self.assertEqual(r.slots(pm),[(0,'pm','20')])


    async def test_manual_skip_schedule_boundaries_preserve_points_and_weekly_signup(self):
        w=self.ui.workspace;t=self.ui.timing
        cases=(('daily','2026-10-22T00:00:00-04:00'),
            ('twice-daily','2026-10-21T12:00:00-04:00'),
            ('daily-am','2026-10-22T00:00:00-04:00'),
            ('weekly','2026-10-25T18:00:00-04:00'),
            ('monthly','2026-11-01T00:00:00-04:00'),
            ('wednesday','2026-10-28T00:00:00-04:00'),
            ('days:wednesday,friday','2026-10-23T00:00:00-04:00'),
            ('away:wednesday','2026-11-04T00:00:00-05:00'))
        with self.clock('2026-10-21T09:00:00'):
            for frequency,next_due in cases:
                with self.subTest(frequency=frequency):
                    self.ui.create_chore('Skip '+frequency,frequency,'5','Keep instructions')
                    qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                    self.db.execute('INSERT INTO claims VALUES(?,?)',(qid,'10'))
                    if frequency!='monthly':self.db.execute('INSERT INTO week_signups VALUES(?,?,?)',(qid,self.ui.week_key(),'10'))
                    self.db.commit()
                    before={table:self.db.execute('SELECT * FROM '+table).fetchall() for table in ('users','completion_log','week_signups')}
                    quest=self.db.execute('SELECT * FROM quests WHERE id=?',(qid,)).fetchone()
                    self.assertIn('Occurrence skipped',w.skip_occurrence(20,qid,self.ui.snapshot(qid)))
                    self.assertEqual(t.state(qid),(next_due,))
                    self.assertFalse(self.ui.ready(qid))
                    self.assertIsNone(self.db.execute('SELECT * FROM claims WHERE quest_id=?',(qid,)).fetchone())
                    self.assertEqual(quest,self.db.execute('SELECT * FROM quests WHERE id=?',(qid,)).fetchone())
                    self.assertEqual(before,{table:self.db.execute('SELECT * FROM '+table).fetchall() for table in before})
                    self.assertEqual(self.db.execute('SELECT actor,next_due FROM occurrence_skips WHERE quest_id=?',(qid,)).fetchone(),('20',next_due))
        for stamp,frequency in (('2026-10-21T12:00:00','twice-daily'),('2026-10-22T00:00:00','daily'),('2026-10-25T18:00:00','weekly')):
            with self.clock(stamp):
                qid=self.db.execute('SELECT id FROM quests WHERE name=?',('Skip '+frequency,)).fetchone()[0]
                self.assertTrue(self.ui.ready(qid))

    async def test_manual_skip_immediate_privacy_double_tap_and_bottom_undo(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            card=w.Card(10,1);button=next(c for c in card.children if getattr(c,'label',None)=='Skip this occurrence')
            await button.callback(Interaction(20))
            self.assertTrue(self.ui.ready(1))
            event=Interaction();await button.callback(event)
            panel=event.wire_result['view']
            self.assertIsInstance(panel,w.LayoutPanel)
            self.assertNotIsInstance(panel.source,w.Confirm)
            self.assertFalse(self.ui.ready(1))
            await button.callback(Interaction())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM occurrence_skips').fetchone(),(1,))
            undo=next(c for c in panel.walk_children() if str(getattr(c,'label','')).startswith('↶ Undo'))
            self.assertIs(panel.children[-1].accessory,undo)
            await undo.callback(Interaction(20));self.assertFalse(self.ui.ready(1))
            await asyncio.gather(undo.callback(Interaction()),undo.callback(Interaction()))
            self.assertTrue(self.ui.ready(1))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM skip_undo_state WHERE undone_at IS NOT NULL').fetchone(),(1,))
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_skip_undo_restores_claim_move_policy_and_preserves_signups(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')")
            self.db.execute("INSERT INTO occurrence_moves VALUES(1,'2026-10-21')")
            self.db.commit()
            self.ui.timing.set_policy(1,'skip')
            previous=(self.ui.timing.state(1),self.ui.timing.policy_state(1))
            w.skip_occurrence(10,1,self.ui.snapshot(1));sid=w.undoable_skip(10)[0]
            self.assertIn('undone',w.undo_skip(10,sid))
            self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone(),('10',))
            self.assertEqual(self.db.execute('SELECT day FROM occurrence_moves WHERE quest_id=1').fetchone(),('2026-10-21',))
            self.assertEqual((self.ui.timing.state(1),self.ui.timing.policy_state(1)),previous)
            self.assertIn('already',w.undo_skip(10,sid))

    async def test_skip_undo_rejects_other_actor_changes_and_next_occurrence(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            w.skip_occurrence(10,1,self.ui.snapshot(1));sid=w.undoable_skip(10)[0]
            self.assertIn('Only',w.undo_skip(20,sid))
            self.db.execute("UPDATE quests SET notes='new instructions' WHERE id=1");self.db.commit()
            self.assertIn('changed',w.undo_skip(10,sid));self.assertIsNone(w.undoable_skip(10))
            w.skip_occurrence(10,2,self.ui.snapshot(2))
            row=self.db.execute('SELECT id,next_due FROM occurrence_skips WHERE quest_id=2').fetchone()
        with self.clock(row[1]):
            self.assertIn('changed',w.undo_skip(10,row[0]))

    async def test_skip_undo_is_atomic_keeps_patterns_and_restores_calendar(self):
        import sqlite3
        w=self.ui.workspace;r=self.ui.repeating
        with self.clock('2026-10-21T09:00:00'):
            r.save(10,1,[2],['day'],r.snapshot(1));patterns=r.slots(1)
            w.skip_occurrence(10,1,self.ui.snapshot(1));sid=w.undoable_skip(10)[0]
            state=self.ui.snapshot(1)
            self.db.execute("CREATE TRIGGER fail_undo_skip BEFORE UPDATE ON skip_undo_state BEGIN SELECT RAISE(ABORT,'test rollback'); END")
            self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):w.undo_skip(10,sid)
            self.assertEqual(self.ui.snapshot(1),state)
            self.assertIsNotNone(w.undoable_skip(10))
            self.db.execute('DROP TRIGGER fail_undo_skip');self.db.commit()
            self.assertIn('undone',w.undo_skip(10,sid))
            self.assertTrue(self.ui.ready(1));self.assertEqual(r.slots(1),patterns)
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_manual_skip_stale_completed_archived_future_and_one_time_are_rejected(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            expected=self.ui.snapshot(1)
            self.db.execute("UPDATE quests SET notes='Changed' WHERE id=1");self.db.commit()
            self.assertIn('changed',w.skip_occurrence(10,1,expected))
            for completed,frequency in ((1,'daily'),(0,'one-time')):
                self.db.execute('UPDATE quests SET completed=?,frequency=? WHERE id=1',(completed,frequency));self.db.commit()
                self.assertNotIn('Occurrence skipped',w.skip_occurrence(10,1,self.ui.snapshot(1)))
                self.assertFalse(any(getattr(c,'label',None)=='Skip this occurrence' for c in w.Card(10,1).children))
            self.db.execute("UPDATE quests SET frequency='daily',completed=0 WHERE id=1");self.db.commit()
            self.db.execute("INSERT INTO occurrence_moves VALUES(1,'2026-10-22')");self.db.commit()
            self.assertNotIn('Occurrence skipped',w.skip_occurrence(10,1,self.ui.snapshot(1)))
            self.db.execute('DELETE FROM occurrence_moves');self.db.commit()
            await self.app.bot.get_command('deletequest').callback(SimpleNamespace(author=SimpleNamespace(id=10),send=AsyncMock()),1)
            self.assertIn('changed',w.skip_occurrence(10,1,self.ui.snapshot(1)))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM occurrence_skips').fetchone(),(0,))

    async def test_manual_skip_moved_weekly_checklist_help_and_reminder_cycle(self):
        w=self.ui.workspace;p=self.ui.planning;t=self.ui.timing
        with self.clock('2026-10-21T09:00:00'):
            self.assertIn('saved',p.save_plan(2,'10','First\nSecond',p.plan(2)).lower())
            old_cycle=p.cycle(2)
            self.db.execute('INSERT INTO checklist_checks VALUES(?,?,?,?)',(2,old_cycle,0,'10'))
            self.db.execute("INSERT INTO occurrence_moves VALUES(2,'2026-10-21')");self.db.commit()
            self.assertIn('saved',p.report_help(10,2,'Need supplies','Soap',p.help_snapshot(2)).lower())
            self.db.execute('INSERT INTO week_signups VALUES(?,?,?)',(2,self.ui.week_key(),'10'));self.db.commit()
            p.save_reminders(10,True,'09:00',p.settings(10))
            self.assertIn('Occurrence skipped',w.skip_occurrence(10,2,self.ui.snapshot(2)))
            self.assertEqual(t.state(2),('2026-10-25T18:00:00-04:00',))
            self.assertIsNone(self.db.execute('SELECT day FROM occurrence_moves WHERE quest_id=2').fetchone())
            self.assertFalse(p.checked(2));self.assertIsNone(p.help_record(2))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM checklist_checks').fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_help').fetchone(),(1,))
            await p.send_due_reminders();self.dm.send.assert_not_awaited()
            self.assertFalse(any(q[0]==2 for q,uid in p.project(t.now().date(),flexible=True)))

    async def test_manual_skip_atomic_failure_and_restart_persistence(self):
        import sqlite3
        from chore_timing import ChoreTiming
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            expected=self.ui.snapshot(1)
            before=list(self.db.iterdump())
            self.db.execute("CREATE TRIGGER fail_manual_skip BEFORE INSERT ON chore_timing BEGIN SELECT RAISE(ABORT,'test failure'); END;");self.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):w.skip_occurrence(10,1,expected)
            self.db.execute('DROP TRIGGER fail_manual_skip');self.db.commit()
            self.assertEqual(before,list(self.db.iterdump()))
            self.assertIn('Occurrence skipped',w.skip_occurrence(10,1,expected))
            with closing(sqlite3.connect(Path(self.temp.name)/'sprig.db')) as reopened:
                restored=ChoreTiming(dict(self.app.__dict__),reopened)
                self.assertFalse(restored.ready(1))
                self.assertEqual(reopened.execute('SELECT COUNT(*) FROM occurrence_skips').fetchone(),(1,))
            with self.clock('2026-10-22T00:00:00'):
                self.assertTrue(self.ui.ready(1))

    async def test_manual_skip_pm_dst_and_automatic_policy_wait_for_next_occurrence(self):
        t=self.ui.timing;w=self.ui.workspace
        with self.clock('2026-10-31T13:00:00'):
            self.ui.create_chore('Skip PM DST','daily-pm','5','')
            qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
            t.set_policy(qid,'skip')
            self.assertIn('Occurrence skipped',w.skip_occurrence(10,qid,self.ui.snapshot(qid)))
            self.assertEqual(t.state(qid),('2026-11-01T12:00:00-05:00',))
        with self.clock('2026-11-01T11:59:00'):
            self.app.reset_due_quests();self.assertFalse(self.ui.ready(qid))
        with self.clock('2026-11-01T12:00:00'):
            self.app.reset_due_quests();self.assertTrue(self.ui.ready(qid))


    async def test_workspace_move_only_one_occurrence_retains_frequency(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;modal=w.MoveModal(10,1,self.ui.snapshot(1),lambda:w.Card(10,1))
            modal.day._value='tomorrow';event=Interaction();await modal.on_submit(event)
            self.assertIsNone(self.db.execute('SELECT day FROM occurrence_moves WHERE quest_id=1').fetchone())
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
            self.assertFalse(self.ui.ready(1))
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=1').fetchone(),('daily',))
        with self.clock('2026-10-21T10:00:00'):
            self.assertTrue(self.ui.ready(1))
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            self.assertIsNone(self.db.execute('SELECT day FROM occurrence_moves WHERE quest_id=1').fetchone())

    async def test_workspace_trade_notifications_are_opt_in_and_deduplicated(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'20')");self.db.commit()
            text=self.ui.propose_trade(10,2,1,self.ui.trade_snapshot(2),self.ui.trade_snapshot(1));self.assertIn('proposed',text)
            await self.ui.workspace.notify_trade(1);self.dm.send.assert_not_awaited()
            self.db.execute("INSERT INTO notification_preferences VALUES('20',1)");self.db.commit()
            await self.ui.workspace.notify_trade(1);await self.ui.workspace.notify_trade(1)
            self.dm.send.assert_awaited_once();self.app.bot.get_user.assert_called_once_with(20)

    async def test_workspace_notification_toggle_is_personal_and_opt_in(self):
        w=self.ui.workspace;view=w.Notifications(10)
        self.assertIn('off',view.embed.description)
        self.assertFalse(await view.interaction_check(Interaction(20)))
        event=Interaction();await next(c for c in view.children if getattr(c,'label',None)=='Turn trade DMs on').callback(event)
        self.assertEqual(self.db.execute('SELECT user_id,trade_dm FROM notification_preferences').fetchone(),('10',1))

    async def test_workspace_legacy_delete_archives_and_reset_cannot_duplicate_awards(self):
        context=SimpleNamespace(author=SimpleNamespace(id=10),send=AsyncMock())
        await self.app.bot.get_command('deletequest').callback(context,1)
        self.assertTrue(self.ui.is_archived(1))
        self.assertIsNotNone(self.db.execute('SELECT id FROM quests WHERE id=1').fetchone())
        self.db.execute('UPDATE quests SET completed=1 WHERE id=2');self.db.commit()
        await self.app.bot.get_command('resetquest').callback(context,2)
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(1,))

    async def test_workspace_all_screens_and_large_data_respect_discord_limits(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for n in range(35):self.ui.create_chore(f'Long chore {n:02} '+'x'*65,'daily','5','*'*900,'Kitchen')
            for area in ('mine','pickup','household'):
                for tab in ('due','week','next','all'):
                    for group in ('person','chore','day'):
                        self.assert_screen_limits(w.Browse(10,area,tab=tab,group=group,page=1))
            for view in (w.Dashboard(10),w.Dashboard(301104023405199361),w.Card(10,1),w.Manage(10),w.Trips(10,people=['10','20']),w.Inbox(301104023405199361),w.Guide(10),w.History(10,1,lambda:w.Card(10,1))):
                self.assert_screen_limits(view)


    async def test_workspace_same_card_fast_path_has_one_response(self):
        with self.clock('2026-10-20T10:00:00'):
            card=self.ui.workspace.Card(10,1);event=Interaction()
            await self.claim_once(card,event)
            self.assertFalse(event.response.acknowledged)
            self.assertIsInstance(event.response.payload['view'],self.ui.workspace.Card)


    async def test_workspace_paired_days_are_both_actionable_and_uniquely_counted(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Morning room trash','days:tuesday,friday','5','')
            view=self.ui.workspace.Browse(10,'household',group='day')
            headings=[f.name for f in view.embed.fields if 'Morning room trash' in f.name]
            self.assertEqual(len(headings),2)
            self.assertTrue(any('🟠 Tue' in h for h in headings))
            self.assertTrue(any('🔵 Fri' in h for h in headings))
            self.assertEqual(len(view.entries),3)
            picker=self.source_picker(view)
            self.assertEqual(len({o.value for o in picker.options}),len(picker.options))


    async def test_workspace_exact_date_filter_excludes_flexible_unset_days(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Friday car cleanup','friday','5','')
            view=self.ui.workspace.Browse(10,'household',tab='all',date_filter='2026-10-23')
            self.assertIn('Friday car cleanup',[q[1] for q in view.entries])
            self.assertNotIn(2,[q[0] for q in view.entries])
            self.assertNotIn('Friday car cleanup',[q[1] for q in self.ui.workspace.Browse(10,'household',tab='all',date_filter='2026-10-22').entries])

    async def test_workspace_move_checks_stale_forms_and_restores_on_undo(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;expected=self.ui.snapshot(1)
            first=w.MoveModal(10,1,expected,lambda:w.Card(10,1));first.day._value='today'
            event=Interaction();await first.on_submit(event)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
            stale=w.MoveModal(10,1,expected,lambda:w.Card(10,1));stale.day._value='tomorrow'
            event=Interaction();await stale.on_submit(event)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
            self.assertEqual(self.db.execute('SELECT day FROM occurrence_moves').fetchone(),('2026-10-20',))
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            self.assertIn('undone',self.ui.undo_completion(10,1))
            self.assertEqual(self.db.execute('SELECT day FROM occurrence_moves').fetchone(),('2026-10-20',))

    async def test_workspace_skip_policy_respects_future_moved_occurrence(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.timing.set_policy(1,'skip')
            w=self.ui.workspace;modal=w.MoveModal(10,1,self.ui.snapshot(1),lambda:w.Card(10,1));modal.day._value='2026-10-23'
            event=Interaction();await modal.on_submit(event)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
        with self.clock('2026-10-22T10:00:00'):
            self.app.reset_due_quests()
            self.assertFalse(self.ui.ready(1))
            self.assertEqual(self.db.execute('SELECT day FROM occurrence_moves').fetchone(),('2026-10-23',))

    async def test_workspace_room_field_creates_and_edits_correct_chore(self):
        modal=self.ui.AddChoreModal(10,'daily');modal.name._value='Kitchen counters';modal.notes._value='Wipe';modal.points._value='5';modal.room._value='Kitchen'
        await modal.on_submit(Interaction())
        qid=self.db.execute("SELECT id FROM quests WHERE name='Kitchen counters'").fetchone()[0]
        self.assertEqual(self.db.execute('SELECT category FROM quests WHERE id=?',(qid,)).fetchone(),('Kitchen',))
        edit=self.ui.EditChoreModal(10,qid,'daily',self.ui.snapshot(qid));edit.name._value='Kitchen counters';edit.notes._value='Wipe';edit.points._value='8';edit.room._value='Downstairs'
        await edit.on_submit(Interaction())
        self.assertEqual(self.db.execute('SELECT points,category FROM quests WHERE id=?',(qid,)).fetchone(),(8,'Downstairs'))
        self.assertEqual(self.db.execute('SELECT category FROM quests WHERE id=2').fetchone(),('general',))

    async def test_workspace_legacy_add_and_edit_share_duplicate_and_schedule_guards(self):
        ctx=SimpleNamespace(author=SimpleNamespace(id=10),send=AsyncMock())
        await self.app.bot.get_command('addquest').callback(ctx,'Fill dishwasher','daily',5)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quests WHERE name='Fill dishwasher'").fetchone(),(1,))
        with self.clock('2026-10-20T10:00:00'):
            self.ui.signup(10,1,self.ui.week_key())
            await self.app.bot.get_command('editquest').callback(ctx,1,'frequency',value='monthly')
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=1').fetchone(),('daily',))

    async def test_workspace_ongoing_assignment_requires_confirmation(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;card=w.Card(10,1);event=Interaction()
            await next(c for c in card.children if getattr(c,'label',None)=='Every week · ongoing').callback(event)
            self.assertIsNone(self.db.execute('SELECT assigned_to FROM quests WHERE id=1').fetchone()[0])
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=1').fetchone(),('10',))

    async def test_workspace_admin_tools_use_interaction_member_when_not_cached(self):
        guild=SimpleNamespace(id=1,get_member=lambda uid:None)
        member=SimpleNamespace(id=10,guild_permissions=SimpleNamespace(manage_guild=True))
        view=self.ui.workspace.Dashboard(10,guild,member)
        self.assertIn('Household setup',[c.label for c in view.children if isinstance(c,discord.ui.Button)])

    async def test_workspace_completion_undo_survives_reopen_and_failed_undo_is_atomic(self):
        with self.clock('2026-10-20T10:00:00'):
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            import sqlite3
            external=sqlite3.connect(Path(self.temp.name)/'sprig.db')
            self.assertEqual(external.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,));external.close()
            self.db.execute("CREATE TRIGGER reject_undo BEFORE UPDATE OF undone_at ON completion_log BEGIN SELECT RAISE(ABORT,'undo disk failure'); END;");self.db.commit()
            with self.assertRaises(Exception):self.ui.undo_completion(10,1)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))


    async def test_workspace_expired_moved_skip_resumes_regular_weekday(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Moved Friday chore','friday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Moved Friday chore'").fetchone()[0]
            self.ui.timing.set_policy(qid,'skip')
            w=self.ui.workspace;modal=w.MoveModal(10,qid,self.ui.snapshot(qid),lambda:w.Card(10,qid));modal.day._value='2026-10-21'
            event=Interaction();await modal.on_submit(event)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Confirm').callback(event)
        with self.clock('2026-10-22T10:00:00'):
            self.app.reset_due_quests()
            self.assertIsNone(self.db.execute('SELECT day FROM occurrence_moves WHERE quest_id=?',(qid,)).fetchone())
            self.assertFalse(self.ui.ready(qid))
        with self.clock('2026-10-23T10:00:00'):
            self.assertTrue(self.ui.ready(qid))

    async def test_workspace_next_week_card_cannot_silently_take_others_current_claim(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'20')");self.db.commit()
            card=self.ui.workspace.Card(10,1,offset=1)
            labels=[getattr(c,'label',None) for c in card.children]
            self.assertNotIn('Every week · ongoing',labels)
            self.assertNotIn('Take this week',labels)
            self.assertIn('Take next week',labels)

    async def test_workspace_trade_proposal_uses_saved_id_before_discord_response(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'20')");self.db.execute("INSERT INTO notification_preferences VALUES('20',1)");self.db.commit()
            view=self.ui.TradeOfferView(10,2,requested=1)
            event=Interaction()
            await next(c for c in view.children if getattr(c,'label',None)=='Propose trade').callback(event)
            self.dm.send.assert_awaited_once()
            self.assertEqual(self.db.execute('SELECT trade_id,status FROM trade_notifications').fetchone(),(1,'sent'))
            self.assertIn('preference',event.response.payload['content'])

    async def test_v2_sections_pair_each_due_chore_with_its_done_button(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            panel=self.ui.workspace.render(self.ui.workspace.Browse(10,'mine'))
            rows=self.chore_button_rows(panel)
            self.assertEqual(len(rows),2)
            self.assertTrue(all([b.label for b in row.children[1:]]==['Done','Skip'] for row in rows))
            self.assertIn('5 points',rows[0].children[0].label)
            self.assertTrue(all(panel.page_spec.native_choices or hasattr(c,'_sprig_menu_actions') for c in panel.walk_children() if isinstance(c,(discord.ui.Select,discord.ui.UserSelect))))

    async def test_v2_inline_done_credits_only_the_matching_chore_once(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'))
            button=self.row_action(panel,'Fill dishwasher')
            await asyncio.gather(button.callback(Interaction()),button.callback(Interaction()))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertEqual(self.db.execute('SELECT quest_id FROM completion_log').fetchall(),[(1,)])
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))


    async def test_v2_inline_done_rejects_wrong_person_and_stale_ownership_but_allows_away_owner(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'))
            button=self.row_action(panel,'Fill dishwasher')
            wrong=Interaction(20);await button.callback(wrong)
            self.assertIn('your own',wrong.response.wire_payload[0][0])
            self.assertTrue(wrong.response.wire_payload[1]['ephemeral'])
            self.db.execute("UPDATE claims SET user_id='20' WHERE quest_id=1");self.db.commit()
            await button.callback(Interaction())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            self.db.execute("UPDATE claims SET user_id='10' WHERE quest_id=1");self.db.commit()
            self.ui.attendance.add(10,'2026-10-20','2026-10-20','away')
            away=w.render(w.Browse(10,'mine'))
            done=self.row_action(away,'Fill dishwasher')
            self.assertEqual(done.label,'Done')
            self.assertFalse(done.disabled)
            await done.callback(Interaction())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertEqual(self.db.execute('SELECT quest_id,user_id,actor_id FROM completion_log').fetchall(),[(1,'10','10')])


    async def test_v2_early_and_next_week_rows_offer_details_not_done(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Friday laundry','friday','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Friday laundry'").fetchone()[0]
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=?",(qid,));self.db.commit()
            w=self.ui.workspace
            for tab in ('upcoming','next'):
                panel=w.render(w.Browse(10,'mine',tab=tab))
                rows=self.chore_button_rows(panel)
                self.assertTrue(rows)
                self.assertTrue(all(not row.children[0].disabled for row in rows))
                for row,(qid,_,_) in zip(rows,panel.source.quick_rows):
                    if self.ui.dated.slots(qid):
                        self.assertEqual(row.children[1].label,'Choose date')
                        self.assertFalse(row.children[1].disabled)
                        self.assertFalse(row.children[2].disabled)
                    else:
                        self.assertTrue(row.children[1].disabled)
                        self.assertTrue(row.children[2].disabled)
                self.assertFalse(any(getattr(c,'label',None)=='Done' for c in panel.walk_children()))

    async def test_v2_stale_done_cannot_complete_the_next_twice_daily_slot(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            self.ui.signup(10,1,self.ui.week_key())
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'))
            button=self.row_action(panel,'Fill dishwasher')
            await button.callback(Interaction())
        with self.clock('2026-10-20T13:00:00'):
            event=Interaction();await button.callback(event)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(0,))
            self.assertIn('changed',event.response.payload['content'])


    async def test_v2_navigation_clears_embeds_and_retains_layout_for_cards_and_back(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=w.Browse(10,'household');panel=w.render(view)
            details=self.chore_button_rows(panel)[0].children[0]
            event=Interaction();await details.callback(event)
            wire=event.response.wire_payload
            self.assertIsNone(wire['content']);self.assertEqual(wire['embeds'],[])
            self.assertEqual(wire['attachments'],[])
            self.assertNotIn('embed',wire)
            self.assertIsInstance(wire['view'],w.LayoutPanel)
            card=wire['view'].source
            await next(c for c in card.children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertIsInstance(event.response.wire_payload['view'].source,w.Browse)
            await next(c for c in event.response.wire_payload['view'].walk_children() if getattr(c,'label',None)=='🏠').callback(event)
            self.assertIsInstance(event.response.wire_payload['view'].source,w.Dashboard)


    async def test_v2_editors_and_modal_results_stay_on_v2_private_workspace(self):
        w=self.ui.workspace;view=w.adapt(self.ui.EditChoreView(10,selected=1),10,lambda:w.Card(10,1))
        event=Interaction();await next(c for c in view.children if getattr(c,'label',None)=='Change schedule').callback(event)
        self.assertIsInstance(event.response.wire_payload['view'],w.LayoutPanel)
        editor=w.adapt(self.ui.EditChoreView(10,selected=1),10,lambda:w.Card(10,1))
        event=Interaction();await next(c for c in editor.children if getattr(c,'label',None)=='Edit details').callback(event)
        modal=event.response.payload
        modal.name._value='Fill dishwasher';modal.notes._value='Updated';modal.points._value='5';modal.room._value='Kitchen'
        await modal.on_submit(event)
        self.assertIsInstance(event.response.wire_payload['view'],w.LayoutPanel)
        self.assertEqual(event.response.wire_payload['embeds'],[])

    async def test_v2_shared_launcher_sends_only_private_v2_controls(self):
        event=Interaction();await self.ui.Launcher().open_list(event,'mine')
        args,wire=event.response.wire_payload
        self.assertTrue(wire['ephemeral'])
        self.assertIsInstance(wire['view'],discord.ui.LayoutView)
        self.assertNotIn('embed',wire);self.assertNotIn('content',wire)
        self.assertTrue(await wire['view'].interaction_check(event))
        self.assertFalse(await wire['view'].interaction_check(Interaction(20)))

    async def test_v2_limits_paging_and_nested_controls_are_valid(self):
        with self.clock('2026-10-20T10:00:00'):
            for n in range(22):
                self.ui.create_chore(f'Task {n:02} '+'x'*65,'daily','5','notes')
                qid=self.db.execute('SELECT MAX(id) FROM quests').fetchone()[0]
                self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=?",(qid,))
            self.db.commit();w=self.ui.workspace
            def count(items):
                total=0
                for item in items:
                    total+=1
                    total+=count(item.get('components',[]))
                    if item.get('accessory'):total+=count([item['accessory']])
                return total
            def texts(items):
                out=[]
                for item in items:
                    if item['type']==10:out.append(item['content'])
                    out+=texts(item.get('components',[]))
                return out
            for page in (0,1,4):
                panel=w.render(w.Browse(10,'mine',page=page))
                self.assertLessEqual(len(self.chore_button_rows(panel)),5)
                payload=panel.to_components()
                self.assertLessEqual(count(payload),40)
                self.assertLessEqual(sum(map(len,texts(payload))),4000)
                for item in payload:
                    if item['type']==1:
                        self.assertLessEqual(sum(5 if c['type'] in (3,5,6,7,8) else 1 for c in item['components']),5)
            for source in (w.Dashboard(10),w.Card(10,1),w.Manage(10),w.Trips(10),w.Inbox(301104023405199361),w.Guide(10),self.ui.HouseholdSetup(10),self.ui.FeedbackView(10,1)):
                self.assertLessEqual(count(w.render(source).to_components()),40)



    async def test_v2_serialized_private_message_has_v2_and_ephemeral_flags(self):
        from discord.http import handle_message_parameters
        panel=self.ui.workspace.render(self.ui.workspace.Browse(10,'mine'))
        with handle_message_parameters(view=panel,content=None,embeds=[],attachments=[],flags=discord.MessageFlags(ephemeral=True),allowed_mentions=discord.AllowedMentions.none()) as params:
            self.assertEqual(params.payload['flags'] & (1<<15),1<<15)
            self.assertEqual(params.payload['flags'] & 64,64)
            self.assertIsNone(params.payload['content'])
            self.assertEqual(params.payload['embeds'],[])
            self.assertEqual(params.payload['allowed_mentions']['parse'],[])

    async def test_polished_my_due_list_omits_repeated_name_status_and_keeps_slot(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1")
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            view=self.ui.workspace.Browse(10,'mine',guild=Interaction().guild)
            for field in view.embed.fields:
                self.assertNotIn('Person 10',field.value)
                self.assertNotIn('Due now',field.value)
            self.assertIn('AM slot',str(view.embed.to_dict()))
            self.assertIn('Due now',view.embed.description)
            self.assertIn('5 points',str(view.embed.to_dict()))

    async def test_polished_completed_tab_has_distinct_label_from_done_action(self):
        with self.clock('2026-10-20T10:00:00'):
            view=self.ui.workspace.Browse(10,'mine')
            labels=[getattr(c,'label',None) for c in view.children]
            self.assertIn('Completed',labels);self.assertNotIn('Done',labels)
            panel=self.ui.workspace.render(view)
            self.assertTrue(any(getattr(c,'label',None)=='Done' for c in panel.walk_children()))
            event=Interaction();await next(c for c in view.children if getattr(c,'label',None)=='Completed').callback(event)
            self.assertEqual(event.response.payload['view'].state['tab'],'done')


    async def test_polished_personal_total_refreshes_after_inline_done_and_undo(self):
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("INSERT INTO users(id,points) VALUES('10',40)");self.db.commit()
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'))
            self.assertIn('40 points',panel.children[0].content)
            event=Interaction();await self.row_action(panel,'My bathroom').callback(event)
            self.assertIn('50 points',event.response.payload['embed'].description)
            self.assertIn('undone',self.ui.undo_completion(10,1))
            self.assertIn('40 points',w.Browse(10,'mine').embed.description)


    async def test_points_button_is_private_read_only_and_rejects_other_viewers(self):
        self.db.executemany('INSERT INTO users(id,points,streak) VALUES(?,?,?)',[('10',20,3),('20',45,2)]);self.db.commit()
        before=[line for line in self.db.iterdump() if 'workspace_' not in line];w=self.ui.workspace;event=Interaction()
        await next(c for c in w.Dashboard(10,event.guild).children if c.label=='Points & standings').callback(event)
        panel=event.response.wire_payload['view'];self.assertIsInstance(panel,w.LayoutPanel)
        self.assertIn('20 points',panel.source.embed.description)
        self.assertIn('3 day streak',panel.source.embed.description)
        self.assertTrue(await panel.interaction_check(event))
        other=Interaction(20);self.assertFalse(await panel.interaction_check(other))
        self.assertTrue(other.response.wire_payload[1]['ephemeral'])
        self.assertEqual(before,[line for line in self.db.iterdump() if 'workspace_' not in line])

    async def test_standings_includes_five_people_with_only_two_score_rows_read_only(self):
        w=self.ui.workspace
        self.db.executemany('INSERT INTO users(id,points,streak) VALUES(?,?,?)',[('10',20,2),('20',45,3)])
        self.db.execute("INSERT INTO household_profiles VALUES('30','Dar','⭐',1)")
        self.db.execute("INSERT INTO alternating_members VALUES('40')")
        self.db.execute("UPDATE quests SET assigned_to='50' WHERE id=2");self.db.commit()
        before=list(self.db.iterdump())
        panel=w.Points(10)
        self.assertEqual(len(panel.embed.fields),5)
        self.assertIn('5 household member(s)',panel.embed.footer.text)
        self.assertEqual([field.value for field in panel.embed.fields],['45 points','20 points','0 points','0 points','0 points'])
        self.assertEqual([field.name.split('.')[0] for field in panel.embed.fields],['1','2','3','3','3'])
        self.assertIn('Dar',panel.embed.fields[2].name)
        self.assertEqual(before,list(self.db.iterdump()))
        wire=w.render(panel);wire.to_components();self.assertLessEqual(wire.total_children_count,40)

    async def test_standings_cached_members_without_scores_does_not_register_or_include_bots(self):
        w=self.ui.workspace;guild=SimpleNamespace(id=1)
        members=[SimpleNamespace(id=uid,bot=uid==60,display_name='Person '+str(uid)) for uid in (10,20,30,40,50,60,70)]
        channel=SimpleNamespace(members=members,permissions_for=lambda m:SimpleNamespace(view_channel=m.id!=70,read_message_history=True))
        guild.get_channel=lambda cid:channel if cid==2 else None
        guild.get_member=lambda uid:next((m for m in members if m.id==uid),None)
        before=list(self.db.iterdump());source=w.Points(10,guild)
        self.assertEqual(set(source.name_ids),{'10','20','30','40','50'})
        self.assertTrue(all(field.value=='0 points' for field in source.embed.fields))
        self.assertEqual(before,list(self.db.iterdump()))
        self.assertFalse(self.db.execute('SELECT * FROM users').fetchall())

    async def test_points_standings_handle_empty_users_ties_and_pagination(self):
        w=self.ui.workspace;before=list(self.db.iterdump());empty=w.Points(10)
        self.assertIn('0 points',empty.embed.description)
        self.assertEqual(before,list(self.db.iterdump()))
        self.db.executemany('INSERT INTO users(id,points) VALUES(?,?)',[(str(n),100 if n<3 else 90-n) for n in range(1,9)]);self.db.commit()
        first=w.Points(10,Interaction().guild)
        self.assertTrue(first.embed.fields[0].name.startswith('1.'))
        self.assertTrue(first.embed.fields[1].name.startswith('1.'))
        self.assertTrue(first.embed.fields[2].name.startswith('3.'))
        event=Interaction();await next(c for c in first.children if getattr(c,'label',None)=='Next').callback(event)
        self.assertEqual(len(event.response.payload['embed'].fields),4)
        self.assertTrue(event.response.payload['embed'].fields[0].name.startswith('6.'))
        self.assertLessEqual(len(event.response.wire_payload['view'].to_components()),40)

    async def test_household_keeps_owner_and_due_status_for_context(self):
        with self.clock('2026-10-20T10:00:00'):
            view=self.ui.workspace.Browse(10,'household',tab='due',guild=Interaction().guild)
            field=next(f for f in view.embed.fields if 'My bathroom' in f.name)
            self.assertIn('Person 10',field.value);self.assertIn('Due now',field.value)


    async def test_paging_buttons_immediately_follow_page_numbers_on_all_list_pages(self):
        with self.clock('2026-10-20T10:00:00'):
            for n in range(12):self.ui.create_chore(f'Paged chore {n}','daily','5','')
            sample=self.ui.workspace.Browse(10,'household',tab='all')
            last=(len(sample.entries)-1)//sample.list_page_size
            for page in (0,1,last):
                disabled=[page==0,page==last]
                panel=self.ui.workspace.render(self.ui.workspace.Browse(10,'household',tab='all',page=page))
                footer=next(i for i,c in enumerate(panel.children) if isinstance(c,discord.ui.TextDisplay) and 'Page ' in c.content)
                paging=panel.children[footer+1]
                self.assertIsInstance(paging,discord.ui.ActionRow)
                self.assertEqual([c.label for c in paging.children],['< Prev','Next >'])
                self.assertEqual([c.disabled for c in paging.children],disabled)
                self.assertTrue(isinstance(panel.children[footer+2],discord.ui.Separator) or len(list(panel.walk_children()))==40)
                self.assertTrue(all(c.label in ('< Prev','Next >') for c in paging.children))
                later=[c for row in panel.children[footer+2:] if isinstance(row,discord.ui.ActionRow) for c in row.children]
                self.assertFalse(any(getattr(c,'label',None) in ('< Prev','Next >') for c in later))
            event=Interaction()
            middle=self.ui.workspace.render(self.ui.workspace.Browse(10,'household',tab='all',page=1))
            paging=next(c for c in middle.children if isinstance(c,discord.ui.ActionRow) and [getattr(b,'label',None) for b in c.children]==['< Prev','Next >'])
            await paging.children[1].callback(event)
            self.assertEqual(event.response.payload['view'].state['page'],2)
            self.assertEqual(event.response.payload['view'].state['area'],'household')

    async def test_help_topics_use_task_steps_and_real_button_paths_without_commands(self):
        w=self.ui.workspace;source=w.Guide(10)
        picker=self.source_picker(source)
        self.assertLessEqual(len(picker.options),25)
        self.assertEqual(picker.options[0].value,'Start here')
        for option in picker.options:
            guide=w.Guide(10,option.value)
            self.assertIn('\n\n',guide.embed.description)
            self.assertLess(len(guide.embed.description),1400)
            self.assertNotIn('!points',guide.embed.description)
            self.assertNotIn('!help',guide.embed.description)
            self.assert_screen_limits(guide)
        self.assertIn('My settings → Chore reminders',w.Guide(10,'Set reminders').embed.description)
        self.assertIn('not to an individual chore',w.Guide(10,'Set reminders').embed.description)
        self.assertIn('Give feedback',w.Guide(10,'Suggest a chore change').embed.description)


    async def test_help_topic_selection_old_bookmarks_and_privacy_preserve_data(self):
        w=self.ui.workspace
        before=self.db.execute('SELECT * FROM quests').fetchall()
        guide=w.Guide(10,'Planning and reminders')
        self.assertEqual(guide.recovery_context['topic'],'Set reminders')
        panel=w.render(guide)
        picker=self.source_picker(panel)
        event=Interaction();event.data={'component_type':3,'values':['Finish a chore']}
        await picker.callback(event)
        self.assertEqual(event.response.payload['view'].recovery_context['topic'],'Finish a chore')
        wrong=Interaction(20);await panel.interaction_check(wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
        w.recovery.live.clear();event=Interaction();await refresh.callback(event)
        self.assertEqual(event.response.payload['view'].recovery_context['topic'],'Set reminders')
        self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),before)
        self.assertEqual(w.Guide(10,'unknown old topic').recovery_context['topic'],'Start here')


    async def test_workspace_polish_shared_screens_have_single_refresh_and_navigation_row(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            screens=[w.Chores(10),w.Chores(10,who='everyone'),w.Chores(10,mode='all'),w.PersonalSettings(10),w.PersonColor(10),w.ListLength(10),w.Card(10,1),w.Manage(10),w.Guide(10),w.Notifications(10),
                w.Attention(10),w.Trips(10),w.History(10,1,lambda:w.Card(10,1)),
                w.Inbox(301104023405199361),w.ResetPoints(301104023405199361),
                w.ResetHistory(301104023405199361),self.ui.planning.Reminders(10),
                self.ui.planning.Calendar(10),self.ui.planning.Day(10,self.ui.timing.now().date())]
            for source in screens:
                with self.subTest(screen=type(source).__name__):
                    original=[c for c in source.children if isinstance(c,discord.ui.Button) and c.label not in ('↻','Refresh / Resume')]
                    panel=w.render(source)
                    buttons=[c for c in panel.walk_children() if isinstance(c,discord.ui.Button)]
                    self.assertEqual(sum(c.label=='↻' for c in buttons),1)
                    self.assertFalse(any(c.label=='Refresh / Resume' for c in buttons))
                    calendar_week=getattr(source,'recovery_context',{}).get('screen')=='calendar' and source.recovery_context['mode']=='week'
                    if isinstance(source,w.Card):
                        callbacks=[getattr(c,'_sprig_recovery_callback',c.callback) for c in self.wire_actions(panel)]
                        self.assertTrue(all(getattr(c,'_sprig_recovery_callback',c.callback) in callbacks for c in original if c.label not in ('Back','Dashboard','🏠','Refresh','Refresh / Resume')))
                    else:self.assertTrue(self.controls_preserved(source,panel,original))
                    text=' '.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
                    self.assertNotIn('keeps your place if controls expire',text)
                    if isinstance(source,w.Card):continue
                    nav=next(c for c in panel.walk_children() if isinstance(c,discord.ui.ActionRow) and any(getattr(b,'label',None)=='↻' for b in c.children))
                    self.assertLessEqual(len(nav.children),5)
                    if any(c.label=='🏠' for c in original):self.assertEqual(nav.children[0].label,'🏠')
                    self.assertLessEqual(len(list(panel.walk_children())),40)
                    panel.to_components()

    async def test_workspace_polish_preserves_instruction_lines_and_confirmation_boundary(self):
        w=self.ui.workspace
        instructions='First step\nSecond step\nWarning: leave this open.'
        self.db.execute('UPDATE quests SET notes=? WHERE id=1',(instructions,));self.db.commit()
        source=w.Card(10,1);panel=w.render(source)
        text='\n'.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
        self.assertIn(instructions,text)
        saved=AsyncMock()
        confirm=w.Confirm(10,'Confirm change?','This changes a shared chore.',saved,lambda:w.Card(10,1))
        panel=w.render(confirm)
        cancel=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Cancel')
        event=Interaction();await cancel.callback(event);saved.assert_not_awaited()
        panel=w.render(confirm)
        refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
        w.recovery.live.clear();event=Interaction();await refresh.callback(event)
        saved.assert_not_awaited()

    async def test_points_layout_groups_owner_tools_and_uses_one_refresh(self):
        w=self.ui.workspace
        for owner in (10,301104023405199361):
            source=w.Points(owner)
            panel=w.render(source)
            rows=[c for c in panel.children if isinstance(c,discord.ui.ActionRow)]
            expected=[['🏠','↻','⚙','?'],['< Prev','Next >']]
            if owner==301104023405199361:expected.append(['Reset points','Reset history / Undo'])

            self.assertEqual([[b.label for b in r.children] for r in rows],expected)
            self.assertTrue(rows[1].children[0].disabled)
            self.assertTrue(rows[1].children[1].disabled)
            text=' '.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
            self.assertIn('Page 1 of 1',text)
            self.assertNotIn('Refresh / Resume',text)
            self.assertIn('points',text);self.assertIn('day streak',text)
            panel.to_components();self.assertLessEqual(len(list(panel.walk_children())),40)

    async def test_points_grouped_navigation_refresh_and_owner_reset_stay_safe(self):
        w=self.ui.workspace
        for n in range(20,32):self.db.execute('INSERT OR IGNORE INTO users(id,points) VALUES(?,?)',(str(n),n))
        self.db.commit()
        before=self.db.execute('SELECT * FROM users ORDER BY id').fetchall()
        panel=w.render(w.Points(301104023405199361,page=1))
        reset=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Reset points')
        wrong=Interaction(20);await reset.callback(wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        event=Interaction(301104023405199361);await reset.callback(event)
        self.assertIsInstance(event.response.payload['view'],w.ResetPoints)
        refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
        w.recovery.live.clear();event=Interaction(301104023405199361);await refresh.callback(event)
        self.assertEqual(event.response.payload['view'].recovery_context,{'screen':'points','page':1})
        self.assertEqual(self.db.execute('SELECT * FROM users ORDER BY id').fetchall(),before)

    async def test_household_grouped_layout_keeps_details_context_and_all_controls(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            for n in range(12):self.ui.create_chore(f'Household tidy {n}','daily','5','')
            for group in ('person','chore','day'):
                source=w.Browse(10,'household',tab='week',group=group,page=1,guild=Interaction().guild)
                panel=w.render(source)
                sections=self.chore_button_rows(panel)
                self.assertEqual(len(sections),source.list_page_size)
                self.assertTrue(all(not c.children[0].disabled for c in sections))
                self.assertTrue(all('points' in c.children[0].label for c in sections))
                rows=[c for c in panel.children if isinstance(c,discord.ui.ActionRow)]
                self.assertEqual([[b.label for b in r.children] for r in rows],
                    [['🏠','↻','⚙','?'],['< Prev','Next >'],['Due now','This week','Next week','All chores'],
                     ['Search','Filters','View: '+group,'Unclaimed only']])
                self.assertFalse(any(isinstance(c,discord.ui.Select) for c in panel.walk_children()))
                panel.to_components();self.assertLessEqual(len(list(panel.walk_children())),40)
                event=Interaction();await sections[0].children[0].callback(event)
                card=event.response.wire_payload['view']
                back=next(c for c in card.walk_children() if getattr(c,'label',None) in ('Back','Back to list','Back to chores'))
                event=Interaction();await back.callback(event)
                self.assertEqual(event.response.payload['view'].state['group'],group)
                self.assertEqual(event.response.payload['view'].state['page'],1)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())


    async def test_household_grouped_refresh_preserves_filters_and_rejects_other_account(self):
        w=self.ui.workspace
        source=w.Browse(10,'household',tab='all',group='chore',query='bathroom',unclaimed=True)
        panel=w.render(source)
        rows=[c for c in panel.children if isinstance(c,discord.ui.ActionRow)]
        self.assertEqual([c.label for c in rows[3].children],['Search','Filters','View: chore','All'])
        refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
        wrong=Interaction(20);await refresh.callback(wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        w.recovery.live.clear();event=Interaction();await refresh.callback(event)
        self.assertEqual(event.response.payload['view'].state,source.state)

    async def test_calendar_day_uses_details_rows_and_three_ordered_control_rows(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            for n in range(8):self.ui.create_chore(f'Calendar tidy {n}','daily','5','')
            source=self.ui.planning.Day(10,self.ui.timing.now().date(),guild=Interaction().guild)
            panel=w.render(source)
            sections=self.calendar_sections(panel)
            self.assertEqual(len(sections),5)
            self.assertTrue(all(row.accessory.label=='Details' for row in sections))
            self.assertTrue(all('points' in row.children[0].content for row in sections))
            self.assertFalse(any(row.accessory.label=='?' for row in sections))
            self.assertTrue(all(not c.accessory.disabled for c in sections))
            rows=[c for c in panel.children if isinstance(c,discord.ui.ActionRow)]
            self.assertEqual([[b.label for b in r.children] for r in rows],
                [['🏠','↻','⚙','?'],['Mine','Everyone'],['< Prev','Next >'],['<< Prev day','Today','Next day >>'],['Week','Month'],['Back']])
            self.assertFalse(any(isinstance(c,discord.ui.Select) for c in panel.walk_children()))
            footer=next(c for c in panel.children if isinstance(c,discord.ui.TextDisplay) and 'Page ' in c.content)
            self.assertIn('Chores 1–5 of',footer.content);self.assertNotIn('Refresh / Resume',footer.content)
            event=Interaction();await sections[0].accessory.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Card)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            panel.to_components();self.assertLessEqual(len(list(panel.walk_children())),40)


    async def test_calendar_details_preview_back_and_recovery_keep_date_page_and_scope(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            for n in range(12):self.ui.create_chore(f'Calendar preview {n}','daily','5','')
            from datetime import date
            day=date(2026,10,22)
            source=self.ui.planning.Day(10,day,guild=Interaction().guild,page=1,mode='month')
            panel=w.render(source)
            button=self.calendar_sections(panel)[0].accessory
            wrong=Interaction(20);await button.callback(wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            event=Interaction();await button.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.FutureOccurrence)
            self.assertIn('Thu Oct 22, 2026',event.response.payload['view'].embed.description)
            self.assertFalse(self.db.execute('SELECT * FROM dated_occurrences').fetchall())
            preview=event.response.wire_payload['view']
            back=next(c for c in preview.walk_children() if getattr(c,'label',None) in ('Back','Back to list','Back to chores'))
            event=Interaction();await back.callback(event)
            restored=event.response.payload['view']
            self.assertEqual((restored.day,restored.page,restored.mode),(day,1,'month'))
            refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
            w.recovery.live.clear();event=Interaction();await refresh.callback(event)
            restored=event.response.payload['view']
            self.assertEqual((restored.day,restored.page,restored.mine,restored.mode),(day,1,False,'month'))
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())

    async def test_usual_defaults_preserve_family_fallback_and_allow_permanent_changes(self):
        a=self.ui.attendance
        self.db.executemany('INSERT INTO alternating_members VALUES(?)',[('10',),('20',)]);self.db.commit()
        with self.clock('2026-10-21T10:00:00'):
            now=self.ui.timing.now()
            self.assertFalse(a.at(10,now));self.assertFalse(a.at(20,now))
            for uid in (30,40,50):self.assertTrue(a.at(uid,now))
            self.assertIn('Saved'.lower(),a.set_defaults(30,['10'],'home',[],a.defaults_snapshot(['10']),now).lower())
            self.assertTrue(a.at(10,now));self.assertFalse(a.at(20,now))
            a.set_defaults(30,['10'],'household',[],a.defaults_snapshot(['10']),now)
            self.assertFalse(a.at(10,now))
            a.set_defaults(30,['30'],'away',[],a.defaults_snapshot(['30']),now)
            self.assertFalse(a.at(30,now))
            a.add(30,'2026-10-21','2026-10-21','home')
            self.assertTrue(a.at(30,now));self.assertFalse(a.at(30,now+timedelta(days=1)))
            a.set_defaults(30,['30'],'home',[],a.defaults_snapshot(['30']),now)
            self.assertTrue(a.at(30,now+timedelta(days=1)))

    async def test_usual_defaults_weekdays_opposite_rotation_dst_and_date_override_priority(self):
        a=self.ui.attendance
        with self.clock('2026-10-21T10:00:00'):
            now=self.ui.timing.now()
            a.set_defaults(10,['30'],'weekly',[0,2,4],a.defaults_snapshot(['30']),now)
            self.assertTrue(a.at(30,now));self.assertFalse(a.at(30,now+timedelta(days=1)))
            a.add(30,'2026-10-22','2026-10-22','home')
            self.assertTrue(a.at(30,now+timedelta(days=1)))
            a.set_defaults(10,['10'],'same',[],a.defaults_snapshot(['10']),now)
            a.set_defaults(10,['20'],'opposite',[],a.defaults_snapshot(['20']),now)
        for stamp,home in [('2026-10-25T17:59:59',False),('2026-10-25T18:00:00',True),('2026-11-01T17:59:59',True),('2026-11-01T18:00:00',False)]:
            with self.clock(stamp):
                now=self.ui.timing.now();self.assertEqual(a.at(10,now),home);self.assertEqual(a.at(20,now),not home)
        a.add(10,'2026-11-01','2026-11-01','home')
        with self.clock('2026-11-01T21:00:00'):self.assertTrue(a.at(10,self.ui.timing.now()))

    async def test_usual_defaults_bulk_stale_aba_validation_and_audit_preserve_other_data(self):
        a=self.ui.attendance
        with self.clock('2026-10-21T10:00:00'):
            now=self.ui.timing.now();expected=a.defaults_snapshot(['10','20'])
            quests=self.db.execute('SELECT * FROM quests').fetchall()
            a.set_defaults(30,['10'],'away',[],a.defaults_snapshot(['10']),now)
            self.assertIn('changed',a.set_defaults(30,['10','20'],'home',[],expected,now))
            self.assertEqual(a.profile(20)[0],'household')
            old=a.defaults_snapshot(['10'])
            a.set_defaults(30,['10'],'home',[],old,now)
            a.set_defaults(30,['10'],'away',[],a.defaults_snapshot(['10']),now)
            self.assertIn('changed',a.set_defaults(30,['10'],'home',[],old,now))
            before=a.defaults_snapshot(['10'])
            for mode,days in [('invalid',[]),('weekly',[]),('weekly',[7]),('weekly',['bad'])]:
                self.assertNotIn('saved',a.set_defaults(30,['10'],mode,days,before,now))
                self.assertEqual(a.defaults_snapshot(['10']),before)
            count=self.db.execute('SELECT COUNT(*) FROM availability_default_changes').fetchone()[0]
            self.assertIn('Nothing changed',a.set_defaults(30,['10'],'away',[],before,now))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_default_changes').fetchone()[0],count)
            self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),quests)
            before=a.defaults_snapshot(['10','20'])
            self.db.execute("CREATE TRIGGER fail_default_bulk BEFORE INSERT ON availability_defaults WHEN NEW.user_id='20' BEGIN SELECT RAISE(ABORT,'test failure'); END" )
            with self.assertRaises(sqlite3.IntegrityError):a.set_defaults(30,['10','20'],'home',[],before,now)
            self.assertEqual(a.defaults_snapshot(['10','20']),before)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM availability_default_changes').fetchone()[0],count)

    async def test_usual_defaults_nonowner_ui_confirmation_cancel_and_private_recovery(self):
        w=self.ui.workspace;a=self.ui.attendance
        with self.clock('2026-10-21T10:00:00'):
            source=w.UsualSchedule(20,['10','30'],Interaction(20).guild,'weekly',[0,2])
            panel=w.render(source)
            save=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Save usual schedule')
            wrong=Interaction(10);await save.callback(wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            self.assertEqual(a.profile(10)[0],'household')
            event=Interaction(20);await next(c for c in panel.walk_children() if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertEqual(a.profile(10)[0],'household')
            event=Interaction(20);await save.callback(event)
            self.assertEqual(a.profile(10)[0],'weekly');self.assertEqual(a.profile(30)[0],'weekly')
            self.assertTrue(a.at(10,self.ui.timing.now()))
            panel=w.render(source);w.recovery.live.clear()
            event=Interaction(20);await panel.children[-1].children[0].callback(event)
            self.assertIsInstance(event.response.payload['view'],w.UsualSchedule)
            self.assertEqual(a.profile(10)[0],'weekly')
            self.assertLessEqual(len(list(event.response.wire_payload['view'].walk_children())),40)

    async def test_usual_defaults_home_today_shortcut_expires_back_to_normal(self):
        w=self.ui.workspace;a=self.ui.attendance
        with self.clock('2026-10-21T10:00:00'):
            now=self.ui.timing.now();a.set_defaults(10,['30'],'away',[],a.defaults_snapshot(['30']),now)
            panel=w.render(w.Trips(10,Interaction().guild,['30']))
            picker=next(c for c in panel.source.children if isinstance(c,discord.ui.Select) and c.placeholder=='Quick dates…')
            original=picker.callback
            async def quick(i):
                picker._values=i.data['values'];await original(i)
            picker.callback=quick
            self.assertTrue(any(o.label=='Home today' for o in picker.options))
            event=Interaction();event.data={'component_type':3,'values':['home:today']};await picker.callback(event)
            modal=event.response.payload
            event=Interaction();await modal.on_submit(event)
            self.assertFalse(a.at(30,now))
            confirm=event.response.wire_payload['view']
            event=Interaction();await next(c for c in confirm.walk_children() if getattr(c,'label',None)=='Confirm').callback(event)
            self.assertTrue(a.at(30,now));self.assertFalse(a.at(30,now+timedelta(days=1)))

    async def test_usual_defaults_drive_reminders_workload_and_invalidate_old_trade_snapshot(self):
        a=self.ui.attendance;p=self.ui.planning
        with self.clock('2026-10-21T09:00:00'):
            old=self.ui.reassign_snapshot(1)
            p.save_reminders(10,True,'09:00',p.settings(10))
            async def fetch(uid):
                a.set_defaults(20,['10'],'away',[],a.defaults_snapshot(['10']),self.ui.timing.now())
                return self.dm
            with patch.object(self.app.bot,'get_user',return_value=None),patch.object(self.app.bot,'fetch_user',side_effect=fetch):
                await p.send_due_reminders()
            self.dm.send.assert_not_awaited()
            self.assertNotEqual(self.ui.reassign_snapshot(1),old)
            self.assertEqual(self.ui.insights.calculate(7)['people']['10']['future_home'],0)
            self.assertEqual(self.ui.insights.calculate(7)['people']['10']['planned'],0)

    def workload_clear(self):
        for table in ('quests','claims','week_signups','alternating_members','archived_chores','availability_exceptions','occurrence_moves','chore_timing','completion_log','users'):
            self.db.execute('DELETE FROM '+table)
        self.db.commit()

    def workload_chore(self,frequency,points,owner=None,completed=0,reset=None):
        cursor=self.db.execute('INSERT INTO quests(name,frequency,points,assigned_to,completed,reset_after) VALUES(?,?,?,?,?,?)',
            ('Workload fixture '+frequency,frequency,points,str(owner) if owner else None,completed,reset))
        self.db.commit();return cursor.lastrowid

    def workload_completion(self,uid,points,stamp,undone=None,qid=1):
        self.db.execute("INSERT INTO completion_log(quest_id,user_id,chore_name,points,completed_at,before_state,after_state,undone_at) VALUES(?,?,?, ?,?,'{}','{}',?)",(qid,str(uid),'Recorded work',points,stamp,undone))
        self.db.commit()

    async def test_away_pause_due_reminders_forecast_and_sunday_return(self):
        self.workload_clear()
        with self.clock('2026-11-08T09:00:00'):
            self.db.execute("INSERT INTO alternating_members VALUES('20')")
            daily=self.workload_chore('daily',5,20)
            am=self.workload_chore('daily-am',3,20)
            pm=self.workload_chore('daily-pm',4,20)
            friday=self.workload_chore('friday',7,20)
            self.db.executemany('INSERT OR REPLACE INTO chore_timing VALUES(?,?)',[(am,'2026-11-08T00:00:00-05:00'),(pm,'2026-11-08T12:00:00-05:00'),(friday,'2026-11-06T00:00:00-05:00')])
            self.db.commit()
            self.assertTrue(self.ui.ready(daily))
            self.assertEqual(self.ui.insights.calculate(7)['people']['20']['backlog'],0)
            attention=next(row for row in self.ui.workspace.attention_rows() if row[0][0]==daily)
            self.assertTrue(attention[2])
            self.assertFalse(any(q[0]==daily for q,uid in self.ui.planning.project(datetime(2026,11,16).date())))
            self.assertIn(daily,[q[0] for _,q,_ in self.ui.workspace.Chores(20,who='mine').entries])
            self.assertIn(daily,[q[0] for _,q,_ in self.ui.workspace.Chores(20,who='unclaimed').entries])
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=?',(daily,)).fetchone(),('20',))
        with self.clock('2026-11-08T18:01:00'):
            self.assertTrue(self.ui.ready(daily))
            self.assertTrue(self.ui.ready(pm))
            self.assertFalse(self.ui.ready(am))
            self.assertFalse(self.ui.ready(friday))
            data=self.ui.insights.calculate(7)
            self.assertEqual(data['people']['20']['backlog'],9)
            report=self.ui.insights.Report(20)
            self.assertNotIn('Away coverage',str(report.embed.to_dict()))
            self.assertIn('Due now:',str(report.embed.to_dict()))
            detailed=self.ui.insights.Report(20,detail=True)
            restored=self.ui.workspace.recovery.restore(20,detailed.recovery_context,None)
            self.assertTrue(restored.recovery_context['detail'])
        with self.clock('2026-11-09T09:00:00'):
            self.assertTrue(self.ui.ready(am))
        with self.clock('2026-11-13T09:00:00'):
            self.assertTrue(self.ui.ready(friday))

    async def test_workload_scheduled_forecast_is_read_only_and_detail_toggle_recovers(self):
        self.workload_clear()
        with self.clock('2026-11-08T09:00:00'):
            self.workload_chore('friday',5,20)
            self.workload_chore('daily-am',3,20)
            before=list(self.db.iterdump())
            source=self.ui.insights.Report(20)
            self.assertEqual(list(self.db.iterdump()),before)
            button=next(c for c in source.children if getattr(c,'label',None)=='More detail')
            event=Interaction(20)
            await button.callback(event)
            detailed=event.result['view']
            self.assertTrue(detailed.recovery_context['detail'])
            restored=self.ui.workspace.recovery.restore(20,detailed.recovery_context,None)
            self.assertEqual(restored.recovery_context,detailed.recovery_context)
            self.assertIn('Completed per week (past)',str(restored.embed.to_dict()))

    async def test_insights_actual_history_undo_resets_timezone_and_sparse_days(self):
        self.workload_clear()
        with self.clock('2026-10-21T10:00:00'):
            self.workload_completion(10,7,'2026-10-14T12:00:00-04:00')
            self.workload_completion(10,20,'2026-10-15T12:00:00-04:00','2026-10-15T13:00:00-04:00')
            self.workload_completion(10,5,'2026-10-21T01:00:00+00:00')  # Oct 20 Eastern.
            self.workload_completion(10,10,'2026-10-21T14:00:00+00:00')
            self.workload_completion(20,21,'2026-10-20T12:00:00')
            self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',5000,9)");self.db.commit()
            before=list(self.db.iterdump());data=self.ui.insights.calculate(28)
            self.assertEqual(list(self.db.iterdump()),before)
            self.assertEqual(data['observed'],7)
            self.assertEqual(data['people']['10']['earned'],12)
            self.assertEqual(data['people']['10']['today'],10)
            self.assertAlmostEqual(data['people']['10']['earned_daily'],12/7)
            self.assertEqual(data['people']['20']['earned_daily'],3)
            self.db.execute("UPDATE users SET points=0,streak=0 WHERE id='10'");self.db.commit()
            self.assertEqual(self.ui.insights.calculate(28)['people']['10']['earned'],12)

    async def test_insights_fixed_flexible_twice_daily_and_unclaimed_budget_math(self):
        self.workload_clear()
        with self.clock('2026-10-21T10:00:00'):
            self.workload_chore('daily',5,10)
            self.workload_chore('twice-daily',3,10)
            self.workload_chore('daily-am',2,10);self.workload_chore('daily-pm',4,10)
            self.workload_chore('weekly',7,10);self.workload_chore('monthly',31,10)
            self.workload_chore('friday',11,10);self.workload_chore('days:tuesday,friday',2,10)
            self.workload_chore('away:saturday',13,10)
            self.workload_chore('daily',4)
            data=self.ui.insights.calculate(7)
            expected=35+42+14+28+7+7+11+4+13
            self.assertAlmostEqual(data['people']['10']['planned'],expected)
            self.assertAlmostEqual(data['unclaimed'],28)
            self.assertAlmostEqual(data['planned_total'],expected+28)
            self.assertIsNone(data['people']['10']['earned_daily'])

    async def test_insights_week_signups_stop_and_sunday_handoff_is_split(self):
        self.workload_clear()
        with self.clock('2026-10-21T10:00:00'):
            daily=self.workload_chore('daily-pm',5)
            flexible=self.workload_chore('weekly',7)
            for qid in (daily,flexible):
                self.db.executemany('INSERT INTO week_signups VALUES(?,?,?)',[(qid,'2026-10-18','10'),(qid,'2026-10-25','20')])
            self.db.commit();data=self.ui.insights.calculate(7)
            self.assertAlmostEqual(data['people']['10']['planned'],23.75)
            self.assertAlmostEqual(data['people']['20']['planned'],18.25)
            self.assertAlmostEqual(data['unclaimed'],0)
            self.assertGreater(self.ui.insights.calculate(28)['unclaimed'],0)

    async def test_insights_home_day_rotation_exceptions_dst_and_zero_denominator(self):
        self.workload_clear()
        with self.clock('2026-10-21T10:00:00'):
            self.db.execute("INSERT INTO alternating_members VALUES('10')")
            self.workload_chore('daily',5,10);self.workload_chore('daily',10,20)
            self.ui.attendance.add(10,'2026-10-22','2026-10-22','home')
            self.ui.attendance.add(20,'2026-10-22','2026-11-18','away')
            data=self.ui.insights.calculate(28)
            self.assertAlmostEqual(data['people']['10']['future_home'],15)
            self.assertAlmostEqual(data['people']['10']['planned_home'],85/15)
            self.assertEqual(data['people']['20']['future_home'],0)
            self.assertIsNone(data['people']['20']['planned_home'])
            self.assertEqual(data['people']['20']['away'],0)
            self.assertEqual(data['people']['20']['planned'],0)

    async def test_insights_moves_completed_periods_and_undated_work_are_not_duplicated(self):
        self.workload_clear()
        with self.clock('2026-10-21T10:00:00'):
            daily=self.workload_chore('daily',5,10)
            one=self.workload_chore('one-time',12,20)
            loose=self.workload_chore('one-time',8)
            weekly=self.workload_chore('weekly',7,10)
            monthly=self.workload_chore('monthly',31,20)
            self.db.executemany('INSERT INTO occurrence_moves VALUES(?,?)',[(daily,'2026-10-24'),(one,'2026-10-27'),(weekly,'2026-10-24'),(monthly,'2026-10-24')])
            self.db.execute('INSERT INTO claims VALUES(?,?)',(loose,'20'));self.db.commit()
            data=self.ui.insights.calculate(7)
            self.assertAlmostEqual(data['people']['10']['planned'],35.25)
            self.assertAlmostEqual(data['people']['20']['planned'],43)
            self.assertEqual(data['unplaced'],8)
            self.assertEqual(data['people']['20']['backlog'],8)
            self.workload_clear()
            self.workload_chore('weekly',7,10,1,'2026-10-25T18:00:00-04:00')
            self.workload_chore('monthly',31,10,1,'2026-11-01T00:00:00-04:00')
            self.assertAlmostEqual(self.ui.insights.calculate(7)['people']['10']['planned'],3.25)
            self.workload_clear()
            twice=self.workload_chore('twice-daily',2,10)
            self.db.execute('INSERT INTO occurrence_moves VALUES(?,?)',(twice,'2026-10-24'));self.db.commit()
            self.assertEqual(self.ui.insights.calculate(7)['people']['10']['planned'],20)

    async def test_insights_archive_reassign_points_changes_and_single_claims(self):
        self.workload_clear()
        with self.clock('2026-10-21T10:00:00'):
            qid=self.workload_chore('daily',5,10)
            self.workload_completion(10,5,'2026-10-20T10:00:00-04:00',qid=qid)
            self.assertEqual(self.ui.insights.calculate(7)['people']['10']['planned'],35)
            self.db.execute("UPDATE quests SET points=8,assigned_to='20' WHERE id=?",(qid,));self.db.commit()
            data=self.ui.insights.calculate(7)
            self.assertEqual(data['people']['10']['earned'],5)
            self.assertEqual(data['people']['10']['planned'],0)
            self.assertEqual(data['people']['20']['planned'],56)
            self.db.execute("INSERT INTO archived_chores VALUES(?,'10','2026-10-21')",(qid,));self.db.commit()
            data=self.ui.insights.calculate(7)
            self.assertEqual(data['people']['10']['earned'],5)
            self.assertEqual(data['planned_total'],0)
            self.db.execute('DELETE FROM archived_chores');self.db.execute('UPDATE quests SET assigned_to=NULL')
            self.db.execute('INSERT INTO claims VALUES(?,?)',(qid,'10'));self.db.commit()
            data=self.ui.insights.calculate(7)
            self.assertEqual(data['people']['10']['planned'],0)
            self.assertEqual(data['unclaimed'],56)
            self.assertEqual(data['people']['10']['backlog'],8)

    async def test_insights_leap_month_normalization_and_empty_history_are_explicit(self):
        self.workload_clear()
        with self.clock('2028-02-01T10:00:00'):
            self.workload_chore('monthly',29,10)
            data=self.ui.insights.calculate(28)
            self.assertAlmostEqual(data['people']['10']['planned'],28)
            self.assertEqual(data['people']['10']['planned_daily'],1)
            self.assertEqual(data['observed'],0)
            source=self.ui.insights.Report(10)
            self.assertIn('No completed days',self.ui.insights.Report(10,detail=True).embed.description)
            self.assertIn('Planned per week: **7 points**',source.embed.fields[0].value)
            with self.assertRaises(ValueError):self.ui.insights.calculate(365)

    async def test_insights_private_navigation_methods_recovery_and_large_roster_limits(self):
        self.workload_clear();w=self.ui.workspace
        self.db.execute('DELETE FROM workspace_preferences');self.db.commit()
        with self.clock('2026-10-21T10:00:00'):
            for uid in range(10,25):self.workload_chore('daily',uid,uid)
            guild=SimpleNamespace(id=1,get_member=lambda uid:SimpleNamespace(display_name='Name '+str(uid)+'x'*90))
            source=self.ui.insights.Report(10,guild,28,1,'name')
            before=[line for line in self.db.iterdump() if 'workspace_' not in line]
            panel=w.render(source)
            self.assertEqual(len(source.embed.fields),5)
            self.assertLessEqual(len(list(panel.walk_children())),40)
            panel.to_components()
            wrong=Interaction(20);self.assertFalse(await panel.interaction_check(wrong))
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            methods=next(c for c in panel.walk_children() if getattr(c,'label',None)=='How this is calculated')
            event=Interaction();await methods.callback(event)
            help_panel=event.response.wire_payload['view']
            back=next(c for c in help_panel.walk_children() if getattr(c,'label',None) in ('Back','Back to list','Back to chores'))
            event=Interaction();await back.callback(event)
            self.assertEqual(event.response.payload['view'].recovery_context,source.recovery_context)
            refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
            w.recovery.live.clear();event=Interaction();await refresh.callback(event)
            self.assertEqual(event.response.payload['view'].recovery_context,source.recovery_context)
            source=self.ui.insights.Report(10,guild,28,0,'planned');panel=w.render(source)
            body=next(c for c in panel.children if isinstance(c,discord.ui.Container))
            self.assertEqual(len(body.children),5)
            self.assertLessEqual(sum(len(c.content) for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay)),4000)
            picker=self.source_picker(panel)
            event=Interaction();event.data={'component_type':3,'values':['7']};await picker.callback(event)
            self.assertEqual(event.result['view'].data['days'],7)
            self.assertEqual([line for line in self.db.iterdump() if 'workspace_' not in line],before)
            self.dm.send.assert_not_awaited()


    async def test_compact_remaining_secondary_screen_matrix_retains_controls_and_privacy(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-21T10:00:00'):
            raw_screens=[self.ui.AddChoreMenu(10),self.ui.WeekdayMenu(10),self.ui.RepeatMenu(10,'two-days'),
                self.ui.RepeatMenu(10,'alternating'),self.ui.HouseholdSetup(10),self.ui.EditChoreView(10,selected=1),
                self.ui.RemoveChoreView(10),self.ui.RemoveChoreView(10,removed=True),self.ui.ReassignView(10,qid=1),
                self.ui.DropChoreView(10,2,self.ui.reassign_snapshot(2)),self.ui.TradeOfferView(10,2),
                self.ui.TradeInboxView(10),self.ui.MissedChoreView(10,1,self.ui.snapshot(1)),
                self.ui.ChooseDayView(10,2,self.ui.snapshot(2)),self.ui.AttendanceView(10),self.ui.FeedbackView(10,1)]
            sources=[w.adapt(raw,10,lambda:w.Manage(10)) for raw in raw_screens]
            sources += [w.Manage(10),w.Notifications(10),w.Announcements(301104023405199361),
                w.ResetPoints(301104023405199361),w.ResetHistory(301104023405199361),
                w.Inbox(301104023405199361),w.Trips(10,people=['10']),p.Reminders(10),
                p.HelpStatus(10,2),p.HelpHistory(10,2),p.NeedsHelp(10)]
            for source in sources:
                with self.subTest(screen=type(source).__name__):
                    original=[c for c in source.children if not isinstance(c,discord.ui.Button) or c.label not in ('↻','Refresh / Resume')]
                    panel=w.render(source);wire=list(panel.walk_children())
                    if isinstance(source,w.Card):
                        event=Interaction();await self.activate(panel,'More options',event)
                        more=self.rendered(event)
                        event=Interaction();await self.activate(more,'Manage this chore',event)
                        advanced=self.rendered(event)
                        callbacks=[getattr(c,'_sprig_recovery_callback',c.callback) for page in (panel,more,advanced) for c in self.wire_actions(page)]
                        self.assertTrue(all(getattr(c,'_sprig_recovery_callback',c.callback) in callbacks for c in original if c.label not in ('Back','Dashboard','🏠','Refresh','Refresh / Resume')))
                    else:self.assertTrue(self.controls_preserved(source,panel,original))
                    self.assertTrue(all(isinstance(c,(discord.ui.Select,discord.ui.UserSelect)) for c in wire if isinstance(c,(discord.ui.Select,discord.ui.UserSelect))))
                    self.assertEqual(sum(getattr(c,'label',None)=='↻' for c in wire),1)
                    self.assertLessEqual(len(wire),40)
                    panel.to_components()
                    wrong=Interaction(20)
                    self.assertFalse(await panel.interaction_check(wrong))
                    self.assertTrue(wrong.response.payload[1]['ephemeral'])

    async def test_compact_remaining_calendar_week_and_checklist_keep_all_information(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-21T10:00:00'):
            calendar=p.Calendar(10,guild=Interaction().guild)
            panel=w.render(calendar)
            day_buttons=[c for c in panel.walk_children() if isinstance(c,discord.ui.Button) and any(c.label.startswith(day.title()+' ') for day in ('monday','tuesday','wednesday','thursday','friday','saturday','sunday'))]
            self.assertEqual(len(day_buttons),7)
            self.assertFalse(any(isinstance(c,discord.ui.Select) for c in panel.walk_children()))
            for index in (0,3,6):
                event=Interaction();await day_buttons[index].callback(event)
                self.assertEqual(event.response.payload['view'].day.weekday(),index)
            month=w.render(p.Calendar(10,day=self.ui.timing.now().date(),mode='month'))
            month_text='\n'.join(c.content for c in month.walk_children() if isinstance(c,discord.ui.TextDisplay))
            self.assertIn('```\nMo Tu We Th Fr Sa Su\n',month_text)
            p.save_plan(2,10,'First step\nSecond step',p.plan(2))
            source=p.Checklist(10,2);panel=w.render(source)
            text='\n'.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
            self.assertIn('0/2 steps complete',text)
            labels=[getattr(c,'label',None) for c in panel.walk_children()]
            self.assertIn('First step',labels);self.assertIn('Second step',labels)
            self.assertNotIn('Not checked',text)
            self.assertFalse(p.checked(2))
            self.assertLessEqual(len(list(panel.walk_children())),40)

    async def test_compact_remaining_forms_metadata_and_private_actions_stay_available(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            for raw in (self.ui.AddChoreMenu(10),self.ui.WeekdayMenu(10),self.ui.RepeatMenu(10,'two-days'),self.ui.HouseholdSetup(10)):
                source=w.adapt(raw,10);panel=w.render(source)
                self.assertTrue(source.embed.title)
                self.assertTrue(any(isinstance(c,discord.ui.Container) for c in panel.children))
                self.assertFalse(any(isinstance(c,discord.ui.Separator) for c in panel.children))
                original=[c for c in source.children if not isinstance(c,discord.ui.Button) or c.label!='↻']
                self.assertTrue(self.controls_preserved(source,panel,original))
                self.assertLessEqual(len(list(panel.walk_children())),40)
            panel=w.render(w.Card(10,2))
            content=[line for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay) for line in c.content.splitlines()]
            self.assertTrue(any('Yours' in c for c in content))
            self.assertTrue(any('points' in c and 'Due' in c for c in content))
            source=self.ui.planning.Reminders(10);panel=w.render(source)
            turn_on=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Turn on')
            wrong=Interaction(20);await turn_on.callback(wrong)
            self.assertEqual(self.ui.planning.settings(10)[0],0)
            self.assertIn('private DMs',source.embed.description)

    async def test_list_length_default_five_pages_keep_visible_navigation(self):
        w=self.ui.workspace
        self.db.execute('DELETE FROM workspace_preferences');self.db.commit()
        self.assertEqual(w.page_size(10),5)
        self.db.execute("INSERT INTO workspace_preferences VALUES('10',10)");self.db.commit()
        self.assertEqual(w.page_size(10),5)
        with self.clock('2026-10-21T10:00:00'):
            for n in range(23):self.ui.create_chore(f'Length {n:02} '+'x'*85,'daily','5','','Kitchen')
            for area in ('pickup','household','mine'):
                if area=='mine':self.db.execute("UPDATE quests SET assigned_to='10'");self.db.commit()
                seen=[]
                sample=w.Browse(10,area,tab='all',group='chore')
                for page in range((len(sample.entries)-1)//sample.list_page_size+1):
                    source=w.Browse(10,area,tab='all',page=page,group='chore')
                    panel=w.render(source)
                    sections=self.chore_button_rows(panel)
                    self.assertEqual(len(sections),len(source.quick_rows))
                    self.assertEqual(len(sections),min(source.list_page_size,len(source.entries)-page*source.list_page_size))
                    seen.extend(qid for qid,expected,done in source.quick_rows)
                    self.assertLessEqual(len(list(panel.walk_children())),40)
                    panel.to_components()
                    self.assertTrue(any('Page ' in c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay)))
                    labels=[getattr(c,'label',None) for c in panel.walk_children()]
                    for label in ('Search','Filters','🏠','< Prev','Next >'):
                        self.assertIn(label,labels)
                    self.assertFalse(any(getattr(c,'placeholder',None)=='View & tools…' for c in panel.walk_children()))
                    self.assertEqual(labels.count('↻'),1)
                self.assertEqual(len(seen),len(set(seen)))
                self.assertEqual(len(seen),len(sample.entries))


    async def test_list_length_save_is_personal_validated_and_durable(self):
        w=self.ui.workspace
        view=w.ListLength(10);panel=w.render(view)
        picker=self.source_picker(panel)
        before=self.db.execute('SELECT * FROM quests').fetchall()
        wrong=Interaction(20);wrong.data={'component_type':3,'values':['3']};await picker.callback(wrong)
        self.assertEqual(w.page_size(10),5);self.assertEqual(w.page_size(20),5)
        event=Interaction();event.data={'component_type':3,'values':['3']};await picker.callback(event)
        self.assertEqual(w.page_size(10),3);self.assertEqual(w.page_size(20),5)
        import sqlite3
        with closing(sqlite3.connect(Path(self.temp.name)/'sprig.db')) as check:
            self.assertEqual(check.execute("SELECT list_size FROM workspace_preferences WHERE user_id='10'").fetchone(),(3,))
        for bad in ('0','11','100','bad'):
            current=w.render(w.ListLength(10));select=self.source_picker(current)
            event=Interaction();event.data={'component_type':3,'values':[bad]};await select.callback(event)
            self.assertEqual(w.page_size(10),3)
        for value in (1,5):
            current=w.render(w.ListLength(10));select=self.source_picker(current)
            event=Interaction();event.data={'component_type':3,'values':[str(value)]};await select.callback(event)
            self.assertEqual(w.page_size(10),value)
        self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),before)
        panel=w.render(w.ListLength(10));refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
        w.recovery.live.clear();event=Interaction();await refresh.callback(event)
        self.assertIsInstance(event.response.payload['view'],w.ListLength)


    async def test_list_length_visible_controls_and_inline_actions_recover_safely(self):
        w=self.ui.workspace
        self.db.execute('DELETE FROM workspace_preferences');self.db.commit()
        with self.clock('2026-10-21T10:00:00'):
            for n in range(12):self.ui.create_chore(f'Length due {n:02}','daily','5','')
            source=w.Browse(10,'pickup',tab='all');panel=w.render(source)
            filters=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Filters')
            event=Interaction();await filters.callback(event)
            self.assertIn('Filter chores',event.response.payload['view'].embed.title)
            details=self.chore_button_rows(panel)[0].children[0]
            event=Interaction();await details.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Card)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            self.db.execute("UPDATE quests SET assigned_to='10'");self.db.commit()
            panel=w.render(w.Browse(10,'mine',tab='all'))
            picker=self.source_picker(panel)
            option=picker.options[0]
            event=Interaction();event.data={'component_type':3,'values':[option.value]};await picker.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Card)
            done=self.row_action(panel)
            event=Interaction();await done.callback(event)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
            w.recovery.live.clear();event=Interaction();await refresh.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Browse)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))


    async def test_list_length_calendar_and_saved_offset_follow_preference_changes(self):
        w=self.ui.workspace;p=self.ui.planning
        self.db.execute('DELETE FROM workspace_preferences');self.db.commit()
        with self.clock('2026-10-21T10:00:00'):
            for n in range(22):self.ui.create_chore(f'Length calendar {n:02}','daily','5','')
            day=p.Day(10,self.ui.timing.now().date(),page=1)
            panel=w.render(day)
            self.assertEqual(len(day.embed.fields),5)
            self.assertIn('Chores 6–10',day.embed.footer.text)
            self.assertEqual(len(self.calendar_sections(panel)),5)
            self.assertLessEqual(len(list(panel.walk_children())),40)
            next_day=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Next day >>')
            event=Interaction();await next_day.callback(event)
            self.assertEqual(event.response.payload['view'].day,day.day+timedelta(days=1))
            browse=w.Browse(10,'household',tab='all',page=1)
            context=w.recovery.bookmark(browse);day_context=w.recovery.bookmark(day)
            self.db.execute("INSERT INTO workspace_preferences VALUES('10',2)");self.db.commit()
            restored=w.recovery.restore(10,context,Interaction().guild)
            self.assertEqual(restored.state['page'],2)
            self.assertIn(browse.quick_rows[0][0],[row[0] for row in restored.quick_rows])
            restored_day=w.recovery.restore(10,day_context,Interaction().guild)
            self.assertEqual(restored_day.page,2)


    async def test_dashboard_groups_every_control_once_with_short_points_summary(self):
        w=self.ui.workspace
        for owner in (10,301104023405199361):
            guild=SimpleNamespace(id=1,get_member=lambda uid:None)
            member=SimpleNamespace(id=owner,guild_permissions=SimpleNamespace(manage_guild=True))
            w.render(w.Browse(owner,'pickup'))
            panel=w.render(w.Dashboard(owner,guild,member))
            labels=[c.label for c in panel.walk_children() if isinstance(c,discord.ui.Button)]
            self.assertEqual(labels[:4],['🏠','↻','⚙','?'])
            self.assertEqual(len(labels),len(set(labels)))
            for label in ('Needs attention','Chores','Points & standings'):self.assertIn(label,labels)
            for label in ('Calendar','Household chores','Manage chores','List length','Chore reminders','Trade alerts'):self.assertNotIn(label,labels)
            self.assertEqual('Update announcements' in labels,owner==301104023405199361)
            self.assertLessEqual(panel.total_children_count,40)
            self.assertIn('points ·',panel.children[0].content)
            event=Interaction(owner);await self.activate(panel,'Chores',event)
            self.assertIsInstance(self.rendered(event).source,w.Chores)
            event=Interaction(owner);await self.activate(panel,'⚙',event)
            self.assertIsInstance(self.rendered(event).source,w.PersonalSettings)
            panel.to_components()

    async def test_dashboard_grouped_controls_navigate_and_refresh_privately_after_restart(self):
        w=self.ui.workspace;panel=w.render(w.Dashboard(10))
        help_button=next(c for c in panel.walk_children() if getattr(c,'label',None)=='?')
        event=Interaction();await help_button.callback(event)
        self.assertIsInstance(event.response.payload['view'],w.PageHelp)
        refresh=next(c for c in panel.walk_children() if getattr(c,'label',None)=='↻')
        wrong=Interaction(20);await refresh.callback(wrong)
        self.assertTrue(wrong.response.payload[1].get('ephemeral'))
        w.recovery.live.clear()
        event=Interaction();await refresh.callback(event)
        self.assertIsInstance(event.response.payload['view'],w.Dashboard)

    async def test_pickup_footer_has_three_ordered_button_rows_and_one_refresh(self):
        w=self.ui.workspace
        for tab in ('due','week','next','all'):
            with self.subTest(tab=tab):
                panel=w.render(w.Browse(10,'pickup',tab=tab))
                rows=[c for c in panel.children if isinstance(c,discord.ui.ActionRow)]
                self.assertEqual([[b.label for b in r.children] for r in rows],
                    [['🏠','↻','⚙','?'],['< Prev','Next >'],['Due now','This week','Next week','All chores'],['Search','Filters']])
                controls=list(panel.walk_children())
                self.assertEqual(sum(getattr(c,'label',None)=='↻' for c in controls),1)
                self.assertNotIn('Refresh / Resume',[getattr(c,'label',None) for c in controls])
                footer=next(c for c in panel.children if isinstance(c,discord.ui.TextDisplay) and 'Page ' in c.content)
                self.assertNotIn('Weeks change',footer.content)
                self.assertNotIn('controls expire',footer.content)

    async def test_pickup_footer_refresh_restores_page_filters_and_dashboard_after_restart(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for n in range(11):self.ui.create_chore(f'Footer {n:02}','daily','5','')
            panel=w.render(w.Browse(10,'pickup',query='Footer',tab='week',page=1))
            refresh=next(b for b in panel.walk_children() if getattr(b,'label',None)=='↻')
            home=next(b for b in panel.walk_children() if getattr(b,'label',None)=='🏠')
            self.assertTrue(refresh.custom_id.endswith(':r'))
            before={t:self.db.execute('SELECT * FROM '+t).fetchall() for t in ('quests','users','claims','completion_log')}
            w.recovery.live.clear()
            event=Interaction();await refresh.callback(event)
            restored=event.response.payload['view']
            self.assertEqual((restored.state['query'],restored.state['tab'],restored.state['page']),('Footer','week',1))
            self.assertEqual(before,{t:self.db.execute('SELECT * FROM '+t).fetchall() for t in before})
            event=Interaction();await home.callback(event)
            self.assertEqual(event.response.payload['view'].state['area'],'pickup')
            current=event.response.wire_payload['view']
            event=Interaction();await next(b for b in current.walk_children() if getattr(b,'label',None)=='🏠').callback(event)
            self.assertIsInstance(event.response.payload['view'],w.Dashboard)

    async def test_pickup_footer_search_filters_and_privacy_survive_combined_row(self):
        w=self.ui.workspace;panel=w.render(w.Browse(10,'pickup'))
        search=next(b for b in panel.walk_children() if getattr(b,'label',None)=='Search')
        event=Interaction();await search.callback(event)
        self.assertIsInstance(event.response.payload,discord.ui.Modal)
        filters=next(b for b in panel.walk_children() if getattr(b,'label',None)=='Filters')
        event=Interaction();await filters.callback(event)
        self.assertEqual(event.response.payload['view'].embed.title,'Filter chores')
        refresh=next(b for b in panel.walk_children() if getattr(b,'label',None)=='↻')
        event=Interaction(20);await refresh.callback(event)
        self.assertTrue(event.response.wire_payload[1]['ephemeral'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM claims').fetchone(),(0,))

    async def test_stable_paging_disabled_buttons_are_noops_and_single_page_keeps_both(self):
        w=self.ui.workspace
        panel=w.render(w.Browse(10,'pickup'))
        row=next(c for c in panel.children if isinstance(c,discord.ui.ActionRow) and [getattr(b,'label',None) for b in c.children]==['< Prev','Next >'])
        self.assertTrue(all(b.disabled for b in row.children))
        before=list(self.db.iterdump())
        for button in row.children:
            event=Interaction();await button.callback(event)
            self.assertIsNone(event.response.payload)
            self.assertIsNone(event.result)
        self.assertEqual(before,list(self.db.iterdump()))
        empty=w.render(w.Browse(10,'pickup',query='does not exist'))
        row=next(c for c in empty.children if isinstance(c,discord.ui.ActionRow) and [getattr(b,'label',None) for b in c.children]==['< Prev','Next >'])
        self.assertTrue(all(b.disabled for b in row.children))

    async def test_stable_paging_pickup_positions_and_component_limit_on_every_boundary(self):
        w=self.ui.workspace
        def count(items):
            return sum(1+count(item.get('components',[]))+count([item['accessory']] if item.get('accessory') else []) for item in items)
        with self.clock('2026-10-20T10:00:00'):
            for n in range(15):self.ui.create_chore(f'Stable {n:02}','daily','5','')
            for page,disabled in ((0,[True,False]),(1,[False,False]),(2,[False,True])):
                panel=w.render(w.Browse(10,'pickup',query='Stable',page=page))
                footer=next(i for i,c in enumerate(panel.children) if isinstance(c,discord.ui.TextDisplay) and 'Page ' in c.content)
                row=panel.children[footer+1]
                self.assertEqual([b.label for b in row.children],['< Prev','Next >'])
                self.assertEqual([b.disabled for b in row.children],disabled)
                self.assertLessEqual(count(panel.to_components()),40)

    async def test_stable_paging_calendar_and_other_workspace_lists_keep_fixed_pair(self):
        w=self.ui.workspace;p=self.ui.planning;owner=301104023405199361
        day=p.Day(10,datetime(2026,10,20).date())
        views=[(day,('< Prev','Next >')), (w.Points(10),('< Prev','Next >')),
            (w.History(10,1,lambda:w.Dashboard(10)),('< Prev','Next >')),
            (w.Attention(10),('< Prev','Next >')),(w.Inbox(owner),('< Prev','Next >')),
            (w.ResetHistory(owner),('< Prev','Next >')),(w.Trips(10),('< Prev','Next >')),
            (p.HelpHistory(10,1),('< Prev','Next >')),(p.NeedsHelp(10),('< Prev','Next >'))]
        for view,labels in views:
            with self.subTest(view=type(view).__name__):
                panel=w.render(view)
                rows=[c for c in panel.children if isinstance(c,discord.ui.ActionRow) and tuple(getattr(b,'label',None) for b in c.children)==labels]
                self.assertEqual(len(rows),1)
        panel=w.render(day)
        temporal=[b for b in panel.walk_children() if getattr(b,'label',None) in ('<< Prev day','Next day >>')]
        self.assertEqual(len(temporal),2);self.assertTrue(all(not b.disabled for b in temporal))

    async def test_daily_am_pm_have_independent_weekly_owners_and_completions(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Empty dishwasher AM','daily-am','5','')
            self.ui.create_chore('Empty dishwasher PM','daily-pm','5','')
            am,pm=[r[0] for r in self.db.execute("SELECT id FROM quests WHERE name LIKE 'Empty dishwasher %' ORDER BY id")]
            self.assertIn('signed up',self.ui.signup(10,am,self.ui.week_key()))
            self.assertIn('signed up',self.ui.signup(20,pm,self.ui.week_key()))
            self.assertTrue(self.ui.ready(am));self.assertFalse(self.ui.ready(pm))
            await self.ui.PersonalView(10,'mine',selected=am).act(Interaction(10),'done')
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=?',(pm,)).fetchone(),(0,))
        with self.clock('2026-10-20T13:00:00'):
            self.assertTrue(self.ui.ready(pm))
            await self.ui.PersonalView(20,'mine',selected=pm).act(Interaction(20),'done')
            self.assertEqual(self.db.execute('SELECT id,points FROM users ORDER BY id').fetchall(),[('10',5),('20',5)])
            self.assertEqual(self.ui.weekly_owner(am),'10');self.assertEqual(self.ui.weekly_owner(pm),'20')
        with self.clock('2026-10-21T08:00:00'):
            self.app.reset_due_quests()
            self.assertIn(am,[r[0] for r in self.ui.rows(10,'mine')]);self.assertNotIn(pm,[r[0] for r in self.ui.rows(20,'mine')])
        with self.clock('2026-10-21T12:00:00'):
            self.app.reset_due_quests()
            self.assertIn(pm,[r[0] for r in self.ui.rows(20,'mine')])

    async def test_daily_shift_split_is_idempotent_keeps_points_reservations_and_fill_chore(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Empty dishwasher','twice-daily','5','Put dishes away','Kitchen')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Empty dishwasher'").fetchone()[0]
            self.ui.signup(10,qid,self.ui.week_key());self.ui.signup(20,qid,self.ui.week_key(1))
            self.db.execute("INSERT INTO users(id,points) VALUES('10',55)");self.db.commit()
            fill=self.db.execute('SELECT * FROM quests WHERE id=1').fetchone()
            expected=self.ui.reassign_snapshot(qid)
            result=self.ui.workspace.split_daily_shifts(qid,expected);self.assertIn('Split into',result)
            pm=self.db.execute('SELECT pm_id FROM chore_shift_splits WHERE original_id=?',(qid,)).fetchone()[0]
            self.assertEqual(self.ui.weekly_owner(qid),'10');self.assertEqual(self.ui.weekly_owner(qid,1),'20')
            self.assertIsNone(self.ui.weekly_owner(pm));self.assertIsNone(self.ui.weekly_owner(pm,1))
            self.assertEqual(self.db.execute('SELECT frequency,name FROM quests WHERE id=?',(qid,)).fetchone(),('daily-am','Empty dishwasher · AM'))
            self.assertEqual(self.db.execute('SELECT frequency,points,notes,category,assigned_to FROM quests WHERE id=?',(pm,)).fetchone(),('daily-pm',5,'Put dishes away','Kitchen',None))
            self.assertEqual(self.db.execute('SELECT * FROM quests WHERE id=1').fetchone(),fill)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(55,))
            count=self.db.execute('SELECT COUNT(*) FROM quests').fetchone()[0]
            self.assertIn('Already split',self.ui.workspace.split_daily_shifts(qid,expected))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM quests').fetchone()[0],count)

    async def test_split_retains_already_completed_pm_without_another_award(self):
        with self.clock('2026-10-20T13:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            history=self.db.execute('SELECT * FROM completion_log').fetchall()
            self.ui.workspace.split_daily_shifts(1,self.ui.reassign_snapshot(1))
            pm=self.db.execute('SELECT pm_id FROM chore_shift_splits WHERE original_id=1').fetchone()[0]
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=?',(pm,)).fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT * FROM completion_log').fetchall(),history)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertFalse(self.ui.ready(1))

    async def test_split_moves_only_current_pm_single_claim_and_rolls_back_on_failure(self):
        with self.clock('2026-10-20T13:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1")
            self.db.execute("INSERT INTO claims VALUES(1,'10')");self.db.commit()
            self.ui.workspace.split_daily_shifts(1,self.ui.reassign_snapshot(1))
            pm=self.db.execute('SELECT pm_id FROM chore_shift_splits WHERE original_id=1').fetchone()[0]
            self.assertEqual(self.db.execute('SELECT quest_id,user_id FROM claims').fetchall(),[(pm,'10')])
            self.ui.create_chore('Split failure','twice-daily','5','')
            qid=self.db.execute("SELECT id FROM quests WHERE name='Split failure'").fetchone()[0]
            before=self.db.execute('SELECT * FROM quests').fetchall()
            self.db.execute("CREATE TRIGGER reject_split BEFORE INSERT ON chore_shift_splits BEGIN SELECT RAISE(ABORT,'split failed'); END;");self.db.commit()
            with self.assertRaises(Exception):self.ui.workspace.split_daily_shifts(qid,self.ui.reassign_snapshot(qid))
            self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),before)

    async def test_daily_shift_skip_and_overdue_reset_behave_at_boundaries(self):
        with self.clock('2026-10-20T10:00:00'):
            self.ui.create_chore('Morning shift','daily-am','5','')
            am=self.db.execute("SELECT id FROM quests WHERE name='Morning shift'").fetchone()[0]
            self.ui.timing.set_policy(am,'skip')
            self.ui.create_chore('Evening shift','daily-pm','5','')
            pm=self.db.execute("SELECT id FROM quests WHERE name='Evening shift'").fetchone()[0]
        with self.clock('2026-10-20T12:00:00'):
            self.app.reset_due_quests();self.assertFalse(self.ui.ready(am));self.assertTrue(self.ui.ready(pm))
        with self.clock('2026-10-21T08:00:00'):
            self.app.reset_due_quests();self.assertTrue(self.ui.ready(am));self.assertTrue(self.ui.ready(pm))
            await self.ui.PersonalView(20,selected=pm).act(Interaction(20),'claim')
            await self.ui.PersonalView(20,'mine',selected=pm).act(Interaction(20),'done')
            self.assertIn('2026-10-21T12:00',self.db.execute('SELECT reset_after FROM quests WHERE id=?',(pm,)).fetchone()[0])

    async def test_shift_labels_picker_and_split_confirmation_are_clear(self):
        options=self.ui.AddChoreMenu(10).children[0].options
        self.assertIn('daily-am',[o.value for o in options]);self.assertIn('daily-pm',[o.value for o in options])
        self.assertIn('AM',self.ui.timing.label('daily-am'));self.assertIn('PM',self.ui.timing.label('daily-pm'))
        with self.clock('2026-10-20T10:00:00'):
            self.db.execute("UPDATE quests SET frequency='twice-daily' WHERE id=1");self.db.commit()
            view=self.ui.workspace.Card(10,1);picker=self.source_picker(view)
            picker._values=['split'];event=Interaction();await picker.callback(event)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chore_shift_splits').fetchone(),(0,))
            self.assertIn('Existing weekly/ongoing ownership stays on AM',event.response.payload['embed'].description)
            self.assertTrue(await event.response.wire_payload['view'].interaction_check(event))
            self.assertFalse(await event.response.wire_payload['view'].interaction_check(Interaction(20)))



    async def test_help_button_is_persistent_private_and_changes_no_data(self):
        before = [line for line in self.db.iterdump() if 'workspace_' not in line]
        view = self.ui.Launcher()
        self.assertTrue(view.is_persistent())
        button = next(c for c in view.children if c.label == 'Help')
        event = Interaction(20)
        self.assertTrue(await view.interaction_check(event))
        await button.callback(event)
        options = event.response.payload[1]
        self.assertTrue(options['ephemeral'])
        guide = str(options['embed'].to_dict())
        for phrase in ['Chores','Mine','Available','Everyone','Other dates']:
            self.assertIn(phrase, guide)
        self.assertEqual([line for line in self.db.iterdump() if 'workspace_' not in line], before)

    async def test_refresh_updates_existing_dashboard_help_without_reposting(self):
        message = SimpleNamespace(author=SimpleNamespace(id=77), edit=AsyncMock())
        send = AsyncMock()
        channel = SimpleNamespace(id=2, fetch_message=AsyncMock(return_value=message))
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), channel=channel, send=send)
        with patch.object(self.app.bot, '_connection', SimpleNamespace(user=SimpleNamespace(id=77))):
            await self.app.bot.get_command('refreshchoreboard').callback(ctx)
        channel.fetch_message.assert_awaited_once_with(3)
        options = message.edit.call_args.kwargs
        self.assertIn('Tap **Help**', options['content'])
        self.assertIn('Help', [c.label for c in options['view'].children])
        self.assertEqual(send.await_count, 1)

    async def test_slash_enable_does_not_remove_other_remote_commands(self):
        messages=[]
        async def send(content,**kwargs):
            messages.append(content)
        ctx=SimpleNamespace(guild=SimpleNamespace(id=1),send=send)
        with patch.object(self.app.bot.tree,'fetch_commands',new=AsyncMock(return_value=[SimpleNamespace(name='unrelated')])),patch.object(self.app.bot.tree,'sync',new=AsyncMock()) as sync:
            await self.app.bot.get_command('enableprivatechores').callback(ctx)
            sync.assert_not_awaited()
        with patch.object(self.app.bot.tree,'fetch_commands',new=AsyncMock(return_value=[])),patch.object(self.app.bot.tree,'sync',new=AsyncMock()) as sync:
            await self.app.bot.get_command('enableprivatechores').callback(ctx)
            sync.assert_awaited_once()
        self.assertIsNotNone(self.app.bot.tree.get_command('chores',guild=discord.Object(id=1)))


    def recovery_button(self, panel, label):
        return next(c for c in panel.walk_children() if isinstance(c,discord.ui.Button) and (c.label==label or (label=='Back' and c.label in ('Back to list','Back to chores'))))

    def recovery_list(self):
        for index in range(12):
            self.ui.create_chore(f'Task {index:02}','daily','5','Instructions','Kitchen')
        self.db.execute("UPDATE quests SET assigned_to='10' WHERE name LIKE 'Task %'")
        self.db.commit()
        return self.ui.workspace.Browse(10,'household',tab='all',page=1,query='Task',person_id=10,room='Kitchen',group='chore',date_filter='2026-10-20')

    async def test_recovery_expired_control_preserves_filters_page_and_no_action(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=self.recovery_list();panel=w.render(view)
            before=self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone()
            panel.stop();event=Interaction()
            await self.recovery_button(panel,'Next >').callback(event)
            self.assertEqual(event.response.payload['view'].state,view.state)
            self.assertIn('expired',event.response.payload['content'])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),before)

    async def test_recovery_restart_routes_from_durable_record_without_live_callbacks(self):
        with self.clock('2026-10-20T10:00:00'):
            import re,sqlite3
            from contextlib import closing
            w=self.ui.workspace;view=self.recovery_list();panel=w.render(view)
            old=self.recovery_button(panel,'Next >');custom_id=old.custom_id
            with closing(sqlite3.connect(self.temp.name+'/sprig.db')) as other:
                self.assertIsNotNone(other.execute('SELECT bookmark FROM workspace_sessions WHERE token=?',(panel.recovery_token,)).fetchone())
            w.recovery.live.clear()
            event=Interaction();factory=w.recovery.RecoveryControl
            fresh=await factory.from_custom_id(event,discord.ui.Button(label='Next >',custom_id=custom_id),factory.__discord_ui_compiled_template__.fullmatch(custom_id))
            await fresh.callback(event)
            self.assertEqual(event.response.payload['view'].state,view.state)
            self.assertIn('restarted',event.response.payload['content'])

    async def test_recovery_expired_done_only_refreshes_then_fresh_done_works(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'));button=self.recovery_button(panel,'Done')
            w.recovery.live[panel.recovery_token]['created']-=601
            event=Interaction();await button.callback(event)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            fresh=event.response.wire_payload['view']
            await self.recovery_button(fresh,'Done').callback(Interaction())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))

    async def test_recovery_stale_done_refreshes_without_overwriting_shared_change(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'))
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2");self.db.commit()
            event=Interaction();await self.recovery_button(panel,'Done').callback(event)
            self.assertIn('no action was taken',event.response.payload['content'])
            self.assertEqual(event.response.payload['view'].entries,[])
            self.assertEqual(self.db.execute('SELECT completed,assigned_to FROM quests WHERE id=2').fetchone(),(0,'20'))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_recovery_rejects_wrong_person_guild_and_lost_channel_access(self):
        w=self.ui.workspace;panel=w.render(w.Browse(10,'household',query='private search'))
        button=self.recovery_button(panel,'↻');w.recovery.live.clear()
        events=[Interaction(20),Interaction(),Interaction()]
        events[1].guild_id=2
        events[2].channel_id=99
        events[2].guild.get_channel=lambda cid:SimpleNamespace(permissions_for=lambda user:SimpleNamespace(view_channel=False,read_message_history=False))
        for event in events:
            await button.callback(event)
            args,wire=event.response.wire_payload
            self.assertTrue(wire['ephemeral']);self.assertNotIn('private search',args[0])
            self.assertNotIn('view',wire)

    async def test_recovery_live_and_dynamic_dispatch_do_not_double_complete(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'));button=self.recovery_button(panel,'Done')
            event=Interaction();event.id=123456789
            factory=w.recovery.RecoveryControl
            dynamic=await factory.from_custom_id(event,discord.ui.Button(label='Done',custom_id=button.custom_id),factory.__discord_ui_compiled_template__.fullmatch(button.custom_id))
            command=self.app.bot.get_command('done')
            with patch.object(command,'_callback',new=AsyncMock(wraps=command.callback)) as complete:
                await asyncio.gather(button.callback(event),dynamic.callback(event))
                complete.assert_awaited_once()
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))

    async def test_recovery_select_uses_current_interaction_values(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=w.Browse(10,'mine',tab='all');panel=w.render(view)
            picker=self.source_picker(view)
            event=Interaction();event.data={'component_type':3,'values':['2']}
            await picker.callback(event)
            self.assertEqual(event.response.payload['view'].qid,2)


    async def test_recovery_nearest_page_after_other_person_archives_items(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=self.recovery_list();view=w.Browse(10,**dict(view.state,page=2));panel=w.render(view)
            self.db.execute("DELETE FROM quests WHERE name LIKE 'Task %' AND name!='Task 00'");self.db.commit()
            event=Interaction();await self.recovery_button(panel,'↻').callback(event)
            actual=event.response.payload['view']
            self.assertEqual(actual.state['page'],0);self.assertEqual(actual.state['query'],'Task')
            self.assertIn('nearest available page',event.response.payload['content'])

    async def test_recovery_card_back_preserves_parent_list_after_restart(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=self.recovery_list();qid=view.entries[5][0]
            panel=w.render(w.Card(10,qid,lambda:w.Browse(10,**view.state),offset=1))
            w.recovery.live.clear();event=Interaction();await self.recovery_button(panel,'Back').callback(event)
            self.assertEqual(event.response.payload['view'].qid,qid)
            self.assertEqual(event.response.payload['view'].recovery_context['offset'],1)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertEqual(event.response.payload['view'].state,view.state)

    async def test_recovery_calendar_day_preserves_date_scope_mode_and_page(self):
        with self.clock('2026-10-20T10:00:00'):
            from datetime import date
            w=self.ui.workspace;self.recovery_list();day=date(2026,10,20)
            panel=w.render(self.ui.planning.Day(10,day,True,page=1,mode='month'))
            w.recovery.live.clear();event=Interaction();await self.recovery_button(panel,'Next day >>').callback(event)
            result=event.response.payload['view']
            self.assertEqual((result.day,result.page,result.mine,result.mode),(day,1,True,'month'))
            self.assertIn('Nothing was repeated',event.response.payload['content'])

    async def test_recovery_expired_confirmation_returns_to_card_without_replaying(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;save=AsyncMock();panel=w.render(w.Confirm(10,'Drop?','Confirm ownership change',save,lambda:w.Card(10,2)))
            panel.stop();event=Interaction();await self.recovery_button(panel,'Confirm').callback(event)
            save.assert_not_awaited();self.assertIsInstance(event.response.payload['view'],w.Card)
            self.assertEqual(event.response.payload['view'].qid,2)

    async def test_recovery_expired_points_reset_returns_to_scores_and_preserves_history(self):
        w=self.ui.workspace;owner=301104023405199361
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('10',30,4)");self.db.commit()
        panel=w.render(w.ResetPoints(owner,target='10',confirm=True));panel.stop();event=Interaction(owner)
        await self.recovery_button(panel,'Confirm reset').callback(event)
        self.assertIsInstance(event.response.payload['view'],w.Points)
        self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='10'").fetchone(),(30,4))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points_reset_batches').fetchone(),(0,))

    async def test_recovery_dashboard_continue_survives_reopen_and_is_per_person(self):
        w=self.ui.workspace;view=w.Browse(10,'household',tab='next',query='bath',group='person');w.render(view)
        self.assertIsNone(w.recovery.latest(20))
        w.recovery.live.clear();dashboard=w.render(w.Dashboard(10));event=Interaction()
        await self.recovery_button(dashboard,'Continue where I left off').callback(event)
        self.assertEqual(event.response.payload['view'].state,view.state)
        self.assertEqual(w.recovery.latest(10)['state'],view.state)
        self.assertNotIn('Continue where I left off',[getattr(c,'label',None) for c in w.Dashboard(20).children])

    async def test_recovery_unknown_token_fails_privately_without_mutation(self):
        w=self.ui.workspace;event=Interaction();before=self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone()
        await w.recovery.route(event,'0'*32,'0')
        self.assertTrue(event.response.wire_payload[1]['ephemeral'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),before)

    async def test_recovery_saved_view_not_supported_falls_back_safely(self):
        w=self.ui.workspace;event=Interaction()
        await w.recovery.open_saved(event,{'screen':'browse','state':{'removed_option':'old'}})
        self.assertIsInstance(event.response.payload['view'],w.Dashboard)
        self.assertIn('no action was taken',event.response.payload['content'])

    async def test_recovery_rerendered_source_and_explicit_refresh_still_work(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;source=w.Browse(10,'mine');w.render(source);panel=w.render(source)
            event=Interaction();await self.recovery_button(panel,'Done').callback(event)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))


    def recovery_message(self,panel):
        return discord.Message(state=self.app.bot._connection,channel=SimpleNamespace(id=2,guild=None),data={
            'id':'123456789012345678','channel_id':'2','type':0,'content':'',
            'author':{'id':'99','username':'ChoreSprite','discriminator':'0','avatar':None,'bot':True},
            'attachments':[],'embeds':[],'flags':(1<<15)|64,'components':panel.to_components()})

    async def test_recovery_real_view_store_dispatch_handles_dynamic_and_static_once(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;panel=w.render(w.Browse(10,'mine'));button=self.recovery_button(panel,'Done')
            message=self.recovery_message(panel);self.app.bot._connection._view_store.add_view(panel,message_id=message.id)
            event=Interaction();event.id=987654321;event.message=message
            event.data={'component_type':2,'custom_id':button.custom_id};event._state=self.app.bot._connection
            store=self.app.bot._connection._view_store
            store.dispatch_view(2,button.custom_id,event)
            await asyncio.gather(*list(store._ViewStore__tasks))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(10,))
            self.assertIsNotNone(event.response.wire_payload)

    async def test_recovery_real_view_store_recovers_without_registered_old_view(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=self.recovery_list();panel=w.render(view)
            button=self.recovery_button(panel,'Next >');message=self.recovery_message(panel)
            # Match a new bot process: persistent factory exists, source view/callbacks do not.
            w.recovery.live.clear();event=Interaction();event.id=987654322
            event.message=message;event.data={'component_type':2,'custom_id':button.custom_id};event._state=self.app.bot._connection
            store=self.app.bot._connection._view_store
            store.dispatch_view(2,button.custom_id,event)
            await asyncio.gather(*list(store._ViewStore__tasks))
            self.assertIsNotNone(event.response.wire_payload)
            self.assertEqual(event.response.payload['view'].state,view.state)
            self.assertIn('restarted',event.response.payload['content'])


    async def test_recovery_public_launcher_destinations_open_private_recoverable_views(self):
        for label in ('Help','Who’s home?','Manage chores'):
            event=Interaction();launcher=self.ui.Launcher()
            await next(c for c in launcher.children if getattr(c,'label',None)==label).callback(event)
            args,wire=event.response.wire_payload
            self.assertTrue(wire['ephemeral'])
            self.assertIsInstance(wire['view'],self.ui.workspace.LayoutPanel)
            self.assertIsNotNone(self.recovery_button(wire['view'],'↻'))


    async def test_recovery_checklist_restores_its_card_and_original_filtered_page(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=self.recovery_list();qid=view.entries[5][0];p=self.ui.planning
            p.save_plan(qid,'5','One step',p.plan(qid))
            back=lambda:w.Card(10,qid,lambda:w.Browse(10,**view.state))
            panel=w.render(p.Checklist(10,qid,back=back));w.recovery.live.clear()
            event=Interaction();await self.recovery_button(panel,'↻').callback(event)
            self.assertIsInstance(event.response.payload['view'],p.Checklist)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None)=='Open chore').callback(event)
            self.assertEqual(event.response.payload['view'].qid,qid)
            await next(c for c in event.response.payload['view'].children if getattr(c,'label',None) in ('Back','Back to list','Back to chores')).callback(event)
            self.assertEqual(event.response.payload['view'].state,view.state)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_recovery_real_view_store_select_opens_selected_chore_privately(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;view=w.Browse(10,'mine',tab='all');panel=w.render(view)
            picker=self.source_picker(view);message=self.recovery_message(panel)
            store=self.app.bot._connection._view_store;store.add_view(panel,message_id=message.id)
            event=Interaction();event.id=987654323;event.message=message
            button=next(row.children[0] for row in self.chore_button_rows(panel) if 'My bathroom' in row.children[0].label)
            event.data={'component_type':2,'custom_id':button.custom_id};event._state=self.app.bot._connection
            store.dispatch_view(2,button.custom_id,event)
            await asyncio.gather(*list(store._ViewStore__tasks))
            self.assertIsNotNone(event.response.wire_payload)
            self.assertEqual(event.response.payload['view'].qid,2)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))



    async def test_page_help_named_screens_context_and_limits(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;p=self.ui.planning
            sources=[w.Dashboard(10),w.Browse(10,'mine'),w.Browse(10,'pickup'),w.Browse(10,'household'),w.Card(10,1),w.Points(10),w.Guide(10),w.Manage(10),w.Trips(10),w.Notifications(10),w.ListLength(10),p.Calendar(10),p.Day(10,self.ui.timing.now().date()),w.Repeating(10,1)]
            for source in sources:
                with self.subTest(screen=type(source).__name__):
                    panel=w.render(source)
                    self.assertTrue(source.page_name)
                    help_buttons=[b for b in panel.walk_children() if getattr(b,'label',None)=='?']
                    self.assertEqual(len(help_buttons),1)
                    self.assertLessEqual(len(list(panel.walk_children())),40)
                    panel.to_components()
                    event=Interaction();await help_buttons[0].callback(event)
                    help_view=event.response.payload['view']
                    self.assertIsInstance(help_view,w.PageHelp)
                    self.assertIn(source.page_name,help_view.embed.title)
                    self.assertTrue(help_view.embed.description)
            self.assertIn('Chore details',w.screen_name(w.Card(10,1)))
            self.assertIn('Calendar day',w.screen_name(p.Day(10,self.ui.timing.now().date())))

    async def test_page_help_returns_exact_place_and_recovers_privately(self):
        with self.clock('2026-10-20T10:00:00'):
            w=self.ui.workspace;source=w.Browse(10,'household',tab='all',page=1)
            panel=w.render(source);event=Interaction()
            await next(b for b in panel.walk_children() if getattr(b,'label',None)=='?').callback(event)
            help_view=event.response.payload['view']
            self.assertFalse(await help_view.interaction_check(Interaction(20)))
            back=Interaction();await next(b for b in help_view.children if getattr(b,'label',None) in ('Back','Back to list','Back to chores')).callback(back)
            self.assertEqual(back.response.payload['view'].state,source.state)
            restored=w.recovery.restore(10,w.recovery.bookmark(help_view),event.guild)
            self.assertIsInstance(restored,w.PageHelp)
            self.assertEqual(restored.embed.description,help_view.embed.description)
            back=Interaction();await next(b for b in restored.children if getattr(b,'label',None) in ('Back','Back to list','Back to chores')).callback(back)
            self.assertEqual(back.response.payload['view'].state,source.state)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))


    async def test_card_groups_every_action_once_and_keeps_private_callbacks(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            self.ui.planning.save_plan(1,'10','One step',self.ui.planning.plan(1))
            for qid in (1,2):
                source=w.Card(10,qid);panel=w.render(source)
                menus=[c for c in panel.walk_children() if isinstance(c,discord.ui.Select)]
                self.assertEqual(sum(c.placeholder=='Actions…' for c in menus),1)
                self.assertTrue(all(c.placeholder=='Actions…' for c in menus))
                actions=self.wire_actions(panel)
                self.assertIn('Edit chore',[c.label for c in actions])
                self.assertNotIn('Edit chore',[getattr(c,'label',None) for c in panel.walk_children()])
                self.assertEqual(sum(getattr(c,'label',None)=='?' for c in panel.walk_children()),1)
                self.assertLessEqual(panel.total_children_count,40)
                panel.to_components()
            panel=w.render(w.Card(10,1))
            wrong=Interaction(20);await self.activate(panel,'Claim',wrong)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            event=Interaction();await self.activate(panel,'Claim',event)
            self.assertEqual(self.db.execute('SELECT user_id FROM claims WHERE quest_id=1').fetchone(),('10',))

    def manage_sections(self,panel):
        return [item for item in panel.walk_children() if isinstance(item,discord.ui.Section) and getattr(item.accessory,'label',None)=='Edit']

    async def test_manage_lands_on_all_active_chores_with_direct_edit_and_search_recovery(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            for n in range(12):self.ui.create_chore(f'Catalog {n:02d}','daily','5','Wipe the shelf','Kitchen')
            self.db.execute("UPDATE quests SET completed=1 WHERE id=2")
            self.db.commit()
            source=w.Manage(10,Interaction().guild,page=1,query='Catalog')
            panel=w.render(source)
            self.assertEqual(len(self.manage_sections(panel)),5)
            toolbar=next(row for row in panel.children if isinstance(row,discord.ui.ActionRow) and [b.label for b in row.children]==['Add chore','Archive chore','Archived chores'])
            self.assertGreater(panel.children.index(toolbar),next(n for n,c in enumerate(panel.children) if isinstance(c,discord.ui.Container)))
            self.assertLessEqual(len(list(panel.walk_children())),40)
            panel.to_components()
            self.assertEqual(w.recovery.restore(10,w.recovery.bookmark(source),Interaction().guild).query,'Catalog')
            self.assertEqual(w.recovery.restore(10,w.recovery.bookmark(source),Interaction().guild).page,1)
            clear=next(b for b in panel.walk_children() if getattr(b,'label',None)=='Clear search')
            event=Interaction();await clear.callback(event)
            self.assertEqual(event.response.payload['view'].query,'')
            all_names=[q[0] for q in w.Manage(10,query='bathroom').manage_details]
            self.assertIn(2,all_names)
            search=next(b for b in panel.walk_children() if getattr(b,'label',None)=='Search')
            event=Interaction();await search.callback(event)
            modal=event.response.payload;modal.term._value='Kitchen'
            event=Interaction();await modal.on_submit(event)
            self.assertEqual(event.response.payload['view'].query,'Kitchen')
            self.assertEqual(event.response.payload['view'].page,0)
            page_source=w.Manage(10,Interaction().guild,page=1,query='Catalog')
            page_panel=w.render(page_source)
            event=Interaction();await self.manage_sections(page_panel)[0].accessory.callback(event)
            modal=event.response.payload
            event=Interaction();await modal.on_submit(event)
            self.assertEqual((event.response.payload['view'].page,event.response.payload['view'].query),(1,'Catalog'))
            self.db.execute("INSERT INTO archived_chores VALUES(2,'10','2026-10-21')");self.db.commit()
            self.assertFalse(w.Manage(10,query='bathroom').manage_details)
            missing=w.Manage(10,query='definitely absent');self.assertEqual(missing.manage_details,[])
            self.assertIn('No matching chores',missing.embed.fields[0].name)
            w.render(missing).to_components()

    async def test_compact_quick_lists_only_actionable_eight_rows_and_no_history_controls(self):
        w=self.ui.workspace
        with self.clock('2026-11-09T09:00:00'):
            self.workload_clear()
            for n in range(19):self.workload_chore('daily',5,10)
            completed=self.workload_chore('one-time',5,10,1)
            self.workload_completion(10,5,'2026-11-09T08:00:00-05:00',qid=completed)
            source=w.QuickList(10,'done',guild=Interaction().guild)
            self.assertEqual(len(source.entries),19)
            panel=w.render(source)
            rows=[c for c in panel.walk_children() if isinstance(c,discord.ui.Section)]
            self.assertEqual(len(rows),8)
            self.assertTrue(all(c.accessory.label=='Done' for c in rows))
            labels=[getattr(c,'label','') for c in panel.walk_children()]
            for label in ('Skip','Completed','This week','Next week','Upcoming','Filters','Search'):
                self.assertNotIn(label,labels)
            self.assertLessEqual(panel.total_children_count,40)
            next_button=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Next >')
            event=Interaction();await next_button.callback(event)
            self.assertEqual(event.response.payload['view'].page,1)
            restored=w.recovery.restore(10,event.response.payload['view'].recovery_context,Interaction().guild)
            self.assertEqual(restored.page,1)
            last=w.render(w.QuickList(10,'done',2))
            self.assertEqual(len(last.source.chunk),3)

    async def test_compact_quick_claim_done_refresh_remove_row_and_reject_replay(self):
        w=self.ui.workspace
        with self.clock('2026-11-09T09:00:00'):
            self.workload_clear()
            qid=self.workload_chore('daily',5)
            panel=w.render(w.QuickList(10,'claim'))
            row=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Section))
            wrong=Interaction(20);await row.accessory.callback(wrong)
            self.assertIsNone(w.ownership(qid)[0])
            event=Interaction();await row.accessory.callback(event)
            self.assertEqual(w.ownership(qid)[0],'10')
            self.assertEqual(event.response.payload['view'].entries,[])
            done=w.render(w.QuickList(10,'done'))
            row=next(c for c in done.walk_children() if isinstance(c,discord.ui.Section))
            event=Interaction();await row.accessory.callback(event)
            self.assertEqual(event.result['view'].entries,[])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            event=Interaction();await row.accessory.callback(event)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            fresh=w.render(w.QuickList(10,'done'))
            self.assertLessEqual(fresh.total_children_count,40)
            self.assertTrue(any('Undo' in str(getattr(c,'label','')) for c in fresh.walk_children()))

    async def test_compact_quick_done_checklist_guard_and_away_and_stale_owner(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-11-09T09:00:00'):
            self.workload_clear()
            qid=self.workload_chore('daily',5,10)
            p.save_plan(qid,'5','Load cups',p.plan(qid))
            panel=w.render(w.QuickList(10))
            action=next(c.accessory for c in panel.walk_children() if isinstance(c,discord.ui.Section))
            event=Interaction();await action.callback(event)
            self.assertIsInstance(event.result['view'],p.Checklist)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=?",(qid,));self.db.commit()
            event=Interaction();await action.callback(event)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            self.assertEqual(w.QuickList(10).entries,[])
            self.ui.attendance.add(20,'2026-11-09','2026-11-09','away')
            away=w.QuickList(20)
            self.assertEqual([q[0] for q in away.entries],[qid])
            panel=w.render(away)
            action=next(c.accessory for c in panel.walk_children() if isinstance(c,discord.ui.Section))
            self.assertFalse(action.disabled)
            event=Interaction(20);await action.callback(event)
            checklist=event.result['view']
            self.assertIsInstance(checklist,p.Checklist)
            self.assertTrue(checklist.step_buttons)
            self.assertFalse(self.ui.available(20))

    async def test_manage_edit_repeat_schedule_saves_and_details_show_full_cadence(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            panel=w.render(w.Manage(10,query='bathroom'))
            event=Interaction()
            await self.manage_sections(panel)[0].accessory.callback(event)
            modal=event.response.payload
            self.assertEqual(modal.repeat.default,'Weekly')
            self.assertEqual(len(modal.children),5)
            modal.name._value=modal.name.default
            modal.points._value=modal.points.default
            modal.repeat._value='Monday and Friday'
            event=Interaction();await modal.on_submit(event)
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=2').fetchone(),('days:monday,friday',),str(event.response.payload))
            self.assertEqual(event.response.payload['view'].query,'bathroom')
            card=w.render(w.Card(10,2))
            text=' '.join(str(getattr(c,'content','')) for c in card.walk_children())
            self.assertIn('**Repeats:** Monday, Friday',text)
            self.assertIn('Repeats: Monday, Friday',str(card.source.embed.to_dict()))
            before=self.db.execute('SELECT * FROM quests ORDER BY id').fetchall()
            stale=Interaction();await modal.on_submit(stale)
            self.assertIn('changed',stale.response.payload['content'])
            self.assertEqual(self.db.execute('SELECT * FROM quests ORDER BY id').fetchall(),before)

    async def test_repeat_edit_roundtrips_all_schedules_and_rejects_invalid_atomically(self):
        with self.clock('2026-10-21T10:00:00'):
            for frequency in self.app.VALID_FREQUENCIES:
                self.assertEqual(self.ui.timing.parse_repeat(self.ui.timing.repeat_text(frequency)),frequency)
            modal=self.ui.EditChoreModal(10,2,'weekly',self.ui.snapshot(2))
            modal.repeat._value='Whenever I feel like it'
            before=self.db.execute('SELECT * FROM quests WHERE id=2').fetchone()
            await modal.on_submit(Interaction())
            self.assertEqual(self.db.execute('SELECT * FROM quests WHERE id=2').fetchone(),before)
            self.db.execute("INSERT INTO repeating_signups VALUES(1,0,'day','10')");self.db.commit()
            modal=self.ui.EditChoreModal(10,1,'daily',self.ui.snapshot(1))
            modal.repeat._value='Monthly'
            event=Interaction();await modal.on_submit(event)
            self.assertIn('Release repeating',event.response.payload[0][0])
            self.assertEqual(self.db.execute('SELECT frequency FROM quests WHERE id=1').fetchone(),('daily',))

    async def test_manage_direct_edit_prefills_saves_privately_and_rejects_stale_retry(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            source=w.Manage(10,query='bathroom');panel=w.render(source)
            edit=self.manage_sections(panel)[0].accessory
            wrong=Interaction(20);await edit.callback(wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            event=Interaction();await edit.callback(event);modal=event.response.payload
            self.assertIsInstance(modal,self.ui.EditChoreModal)
            self.assertEqual(modal.name.default,'My bathroom')
            modal.name._value='My bathroom';modal.notes._value='Use the blue cloth';modal.points._value='15';modal.room._value='Upstairs'
            before=self.db.execute('SELECT * FROM users ORDER BY id').fetchall()
            wrong=Interaction(20);await modal.on_submit(wrong)
            self.assertEqual(self.db.execute('SELECT points FROM quests WHERE id=2').fetchone(),(10,))
            event=Interaction();await modal.on_submit(event)
            self.assertIsInstance(event.response.payload['view'],w.Manage)
            self.assertEqual(event.response.payload['view'].query,'bathroom')
            self.assertEqual(self.db.execute('SELECT points,notes,category,assigned_to FROM quests WHERE id=2').fetchone(),(15,'Use the blue cloth','Upstairs','10'))
            self.assertEqual(self.db.execute('SELECT * FROM users ORDER BY id').fetchall(),before)
            self.db.execute("UPDATE quests SET points=20 WHERE id=2");self.db.commit()
            event=Interaction();await modal.on_submit(event)
            self.assertEqual(self.db.execute('SELECT points FROM quests WHERE id=2').fetchone(),(20,))
            self.assertIn('changed',event.response.payload['content'].lower())


    async def test_undo_dense_household_list_fits_and_remains_usable(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            for n in range(24):
                self.ui.create_chore(f'Overflow chore {n:02}','daily','5','')
                if n%2==0:self.db.execute("UPDATE quests SET assigned_to='10' WHERE name=?",(f'Overflow chore {n:02}',))
            self.db.commit()
            self.assertEqual(w.browse_page_size(10),4)
            w.skip_occurrence(10,1,self.ui.snapshot(1))
            for undo_count in (1,2):
                if undo_count==2:
                    d=self.ui.dated;day=self.ui.timing.now().date()+timedelta(days=1)
                    d.change(10,3,day,'day','skip',d.snapshot(3,day,'day'))
                for area in ('mine','pickup','household'):
                    for tab in ('due','week','all'):
                        for group in ('person','chore','day'):
                            with self.subTest(area=area,tab=tab,group=group,undos=undo_count):
                                panel=w.render(w.Browse(10,area,tab=tab,group=group,page=1))
                                self.assertLessEqual(panel.total_children_count,40)
                                undos=[b for b in panel.walk_children() if str(getattr(b,'label','')).startswith('↶ Undo')]
                                self.assertEqual(len(undos),1)
                                self.assertGreater(len(self.chore_button_rows(panel)),0)
                                self.assertLessEqual(len(self.chore_button_rows(panel)),4)
                                self.assertTrue(any(isinstance(item,discord.ui.TextDisplay) and item.content.startswith('-# Page ') for item in panel.children))
                                self.assertTrue(all(button in [row.accessory for row in panel.layout_plan.slots['undo']] for button in undos))
                                panel.to_components()
                w.render(w.Card(10,2)).to_components()
            panel=w.render(w.Browse(10,'household',tab='all',group='chore',page=1))
            saved=w.recovery.bookmark(panel.source)
            undo=next(b for b in panel.walk_children() if str(getattr(b,'label','')).startswith('↶ Undo'))
            event=Interaction();await undo.callback(event)
            restored=w.recovery.restore(10,saved,event.guild)
            self.assertIsInstance(restored,w.Browse)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))


    async def test_page_templates_preflight_counts_slots_and_no_partial_render(self):
        from chore_pages import PageKind,PageSpec,PagePlan,PageLayoutError,component_count
        with self.assertRaises(ValueError):PageSpec(PageKind.LIST,'')
        plan=PagePlan(PageSpec(PageKind.LIST,'Example list'))
        plan.add_item(discord.ui.ActionRow(discord.ui.Button(label='Undo')),slot='undo')
        plan.add_item(discord.ui.TextDisplay('Page 1 of 1'),slot='footer')
        plan.add_item(discord.ui.TextDisplay('# Example list'),slot='header')
        plan.add_item(discord.ui.TextDisplay('One chore'),slot='content')
        plan.paging(('Previous','Next'),[])
        panel=discord.ui.LayoutView();plan.commit(panel)
        self.assertEqual(panel.children[0].content,'# Example list')
        self.assertEqual(panel.children[-1].children[0].label,'Undo')
        self.assertEqual(component_count(panel.children),panel.total_children_count)
        over=PagePlan(PageSpec(PageKind.LIST,'Too many controls'))
        for n in range(14):over.add_item(discord.ui.Section(discord.ui.TextDisplay(str(n)),accessory=discord.ui.Button(label='Details')))
        self.assertEqual(over.component_count,42)
        target=discord.ui.LayoutView()
        with self.assertRaises(PageLayoutError):over.commit(target)
        self.assertFalse(target.children)
        with self.assertRaises(ValueError):over.add_item(discord.ui.Button(label='Keep me'),optional=True)

    async def test_organized_chores_groups_controls_and_keeps_claim_done_visible(self):
        w=self.ui.workspace
        with self.clock('2026-10-23T09:00:00'):
            for n in range(12):self.ui.create_chore('Readable '+str(n),'daily','5','Put things away.')
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id>2")
            self.db.execute("UPDATE workspace_preferences SET list_size=8 WHERE user_id='10'");self.db.commit()
            for who in ('mine','unclaimed','everyone'):
                source=w.Chores(10,who=who);panel=w.render(source)
                self.assertLessEqual(panel.total_children_count,40)
                labels=[getattr(c,'label',None) for c in panel.walk_children()]
                self.assertNotIn('Edit',labels);self.assertNotIn('Done',labels)
                picker=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select))
                if who=='mine':self.assertEqual(len(picker.options),8)
                wrong=Interaction(20);picker._values=['0'];await picker.callback(wrong)
                self.assertTrue(wrong.response.payload[1]['ephemeral'])
                event=Interaction();await picker.callback(event)
                card=self.rendered(event)
                self.assertTrue(any(getattr(c,'label',None) in ('Claim','Done') for c in card.walk_children()))
                event=Interaction();await self.activate(card,'Back',event)
                self.assertEqual(self.rendered(event).source.state,source.state)

    async def test_person_colors_defaults_saved_choice_privacy_and_back(self):
        w=self.ui.workspace
        names={10:'Dar',20:'John',30:'Kas',40:'Z',301104023405199361:'ginaria'}
        guild=SimpleNamespace(id=1,get_member=lambda uid:SimpleNamespace(display_name=names.get(uid,'Other')))
        for uid,color in [(10,'lavender'),(20,'blue'),(30,'pink'),(40,'orange'),(301104023405199361,'green')]:
            self.assertEqual(w.color_key(uid,guild),color)
            self.assertNotEqual(w.person(uid,guild),names[uid])
        self.assertEqual(w.color_key(50,guild),'none')
        settings=w.PersonalSettings(10,guild,lambda:w.Chores(10,guild))
        color_panel=w.render(w.PersonColor(10,guild,lambda:settings))
        picker=next(c for c in color_panel.walk_children() if isinstance(c,discord.ui.Select))
        picker._values=['blue'];wrong=Interaction(20);wrong.guild=guild
        await picker.callback(wrong)
        self.assertIsNone(self.db.execute("SELECT color FROM person_colors WHERE user_id='10'").fetchone())
        event=Interaction();event.guild=guild;await picker.callback(event)
        self.assertEqual(w.person(10,guild),'🔵 Dar')
        self.assertEqual(w.color_key(20,guild),'blue')
        panel=self.rendered(event);self.assertLessEqual(panel.layout_plan.component_count,40)
        event=Interaction();event.guild=guild;await self.activate(panel,'Back',event)
        self.assertIsInstance(self.rendered(event).source,w.PersonalSettings)
        restored=w.recovery.restore(10,color_panel.source.recovery_context,guild)
        self.assertIsInstance(restored,w.PersonColor)
        picker=next(c for c in w.render(restored).walk_children() if isinstance(c,discord.ui.Select))
        picker._values=['none'];event=Interaction();event.guild=guild;await picker.callback(event)
        self.assertEqual(w.person(10,guild),'Dar')
        picker._values=['invalid'];event=Interaction();event.guild=guild;await picker.callback(event)
        self.assertEqual(w.color_key(10,guild),'none')

    async def test_claim_moves_done_away_from_original_click_position(self):
        w=self.ui.workspace
        with self.clock('2026-10-23T10:00:00'):
            panel=w.render(w.Card(10,1,lambda:w.Chores(10,who='unclaimed')))
            row=next(c for c in panel.walk_children() if isinstance(c,discord.ui.ActionRow) and any(getattr(b,'label',None)=='Claim' for b in c.children))
            self.assertEqual([b.label for b in row.children],['Claim','Back to chores'])
            event=Interaction();await self.activate(panel,'Claim',event)
            claimed=self.rendered(event)
            row=next(c for c in claimed.walk_children() if isinstance(c,discord.ui.ActionRow) and any(getattr(b,'label',None)=='Done' for b in c.children))
            self.assertEqual([b.label for b in row.children],['Back to chores','Done'])
            second=Interaction();await row.children[0].callback(second)
            self.assertIsInstance(self.rendered(second).source,w.Chores)
            self.assertEqual(w.ownership(1)[0],'10')
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone()[0],0)
            deliberate=Interaction();await self.activate(claimed,'Done',deliberate)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone()[0],1)

    async def test_card_signups_more_back_and_quiet_help_preserve_guarded_actions(self):
        w=self.ui.workspace
        panel=w.render(w.Card(10,1,lambda:w.Chores(10,who='everyone')))
        rows=[c for c in panel.walk_children() if isinstance(c,discord.ui.ActionRow)]
        main=next(r for r in rows if any(getattr(c,'label',None)=='Claim' for c in r.children))
        self.assertIn('Back to chores',[c.label for c in main.children])
        help_button=next(c for c in panel.walk_children() if getattr(c,'label',None)=='Need help')
        self.assertEqual(help_button.style,discord.ButtonStyle.secondary)
        self.assertNotIn(help_button,list(main.children))
        menu=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Actions…')
        self.assertEqual(menu.placeholder,'Actions…')
        self.assertNotIn('Edit chore',[o.label for o in menu.options])
        more=next(c for c in panel.walk_children() if isinstance(c,discord.ui.Select) and c.placeholder=='Actions…')
        self.assertIn('Edit chore details',[o.label for o in more.options])
        self.assertFalse(any(getattr(c,'label',None)=='More…' for c in panel.walk_children()))
        wrong=Interaction(20);await self.activate(panel,'Completion history',wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        event=Interaction();await self.activate(panel,'Completion history',event)
        self.assertIsInstance(self.rendered(event).source,w.History)
        event=Interaction();await self.activate(panel,'Back',event)
        self.assertEqual(self.rendered(event).source.state['who'],'everyone')

    async def test_work_card_done_uses_supported_check_mark_emoji(self):
        w=self.ui.workspace
        self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=1");self.db.commit()
        card=w.render(w.Card(10,1))
        done=next(c for c in card.walk_children() if isinstance(c,discord.ui.Button) and c.label=='Done')
        self.assertEqual(done.emoji.name,'✅')
        def inspect(items):
            for item in items:
                self.assertNotEqual(item.get('emoji',{}).get('name'),'✓')
                inspect(item.get('components',[]))
                if item.get('accessory'):inspect([item['accessory']])
                inspect(item.get('options',[]))
        inspect(card.to_components())
        event=Interaction();await self.activate(card,'Done',event)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log WHERE quest_id=1').fetchone()[0],1)
        finished=self.rendered(event)
        text=' '.join(c.content for c in finished.walk_children() if isinstance(c,discord.ui.TextDisplay))
        self.assertIn('Done — nice work! · +',text)
        self.assertFalse(any(isinstance(c,discord.ui.Select) for c in finished.walk_children()))
        reopened=w.render(w.Card(10,1))
        self.assertTrue(any(isinstance(c,discord.ui.Select) for c in reopened.walk_children()))
        self.assertNotIn('**To do**',text)
        back=next(c for c in finished.walk_children() if getattr(c,'label',None)=='Back to chores')
        self.assertEqual(back.style,discord.ButtonStyle.primary)
        self.assertFalse(any(getattr(c,'label',None) in ('Done','Claim','Skip','Need help') for c in finished.walk_children()))
        undo=next(c for c in finished.walk_children() if getattr(c,'label',None)=='↶ Undo')
        self.assertEqual(undo.style,discord.ButtonStyle.secondary)
        self.assertNotIn(1,[q[0] for _,q,_ in w.Chores(10).entries])
        wrong=Interaction(20);await back.callback(wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        event=Interaction();await undo.callback(event)
        self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone()[0],0)
        self.assertIn(1,[q[0] for _,q,_ in w.Chores(10).entries])

    async def test_refresh_daily_sheet_and_card_preserves_context_without_mutation(self):
        w=self.ui.workspace
        for n in range(12):self.ui.create_chore('Refresh '+str(n),'daily','5','Instructions')
        source=w.Chores(10,who='everyone',page=1)
        panel=w.render(source)
        self.assertEqual([c.label for c in panel.walk_children() if isinstance(c,discord.ui.Button) and c.label in ('🏠','↻','⚙','?')][:4],['🏠','↻','⚙','?'])
        before=self.db.execute('SELECT * FROM quests ORDER BY id').fetchall()
        event=Interaction();await self.activate(panel,'↻',event)
        self.assertEqual(self.rendered(event).source.state,source.state)
        self.assertEqual(self.db.execute('SELECT * FROM quests ORDER BY id').fetchall(),before)
        card=w.render(w.Card(10,1,lambda:source))
        self.assertEqual(sum(getattr(c,'label',None)=='↻' for c in card.walk_children()),1)
        event=Interaction();await self.activate(card,'↻',event)
        self.assertEqual(self.rendered(event).source.qid,1)
        self.assertEqual(self.db.execute('SELECT * FROM quests ORDER BY id').fetchall(),before)

    async def test_chore_sheet_highlights_only_selected_scope(self):
        w=self.ui.workspace
        for who,label in [('mine','Mine'),('unclaimed','Available'),('everyone','Everyone')]:
            panel=w.render(w.Chores(10,who=who))
            tabs=[c for c in panel.walk_children() if isinstance(c,discord.ui.Button) and c.label in ('Mine','Available','Everyone')]
            self.assertEqual(len(tabs),3)
            self.assertEqual([c.label for c in tabs if c.style==discord.ButtonStyle.primary],[label])
            self.assertTrue(all(c.style==discord.ButtonStyle.secondary for c in tabs if c.label!=label))
        panel=w.render(w.Chores(10))
        event=Interaction();await self.activate(panel,'Everyone',event)
        tabs=[c for c in self.rendered(event).walk_children() if isinstance(c,discord.ui.Button) and c.label in ('Mine','Available','Everyone')]
        self.assertEqual([c.label for c in tabs if c.style==discord.ButtonStyle.primary],['Everyone'])

    async def test_compact_sheet_plain_rows_eight_chores_names_and_points_on_card(self):
        w=self.ui.workspace
        guild=SimpleNamespace(id=1,get_member=lambda uid:SimpleNamespace(display_name='John'))
        with self.clock('2026-10-23T09:00:00'):
            for n in range(10):self.ui.create_chore('Compact chore '+str(n),'daily','5','Instructions here.')
            self.db.execute("UPDATE quests SET assigned_to='20' WHERE id>3")
            self.db.execute("UPDATE workspace_preferences SET list_size=8 WHERE user_id='10'");self.db.commit()
            source=w.Chores(10,guild,who='everyone');panel=w.render(source)
            text='\n'.join(c.content for c in panel.walk_children() if isinstance(c,discord.ui.TextDisplay))
            rows=[line for line in text.splitlines() if line[:1].isdigit()]
            self.assertEqual(len(rows),8)
            self.assertTrue(all(' · ' in line and '**' not in line and ' pts' not in line and '<@' not in line for line in rows))
            self.assertIn('🔵 John',text)
            self.assertIn('Unclaimed',text)
            self.assertIn('20',source.name_ids)
            card=w.render(w.Card(10,3,guild=guild))
            self.assertIn('5 points','\n'.join(c.content for c in card.walk_children() if isinstance(c,discord.ui.TextDisplay)))
            no_cache=w.render(w.Chores(10,who='everyone'))
            self.assertNotIn('<@','\n'.join(c.content for c in no_cache.walk_children() if isinstance(c,discord.ui.TextDisplay)))

    async def test_version_a_real_eight_row_sheet_icons_repeated_card_render_and_mutations(self):
        w=self.ui.workspace
        with self.clock('2026-10-23T09:00:00'):
            for n in range(12):self.ui.create_chore('Sheet '+str(n),'daily','5','Put things away neatly.')
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id>2")
            self.db.execute("UPDATE workspace_preferences SET list_size=8 WHERE user_id='10'");self.db.commit()
            sheet=w.render(w.Chores(10))
            picker=next(c for c in sheet.walk_children() if isinstance(c,discord.ui.Select))
            self.assertEqual(len(picker.options),8)
            self.assertNotIn('Done',[getattr(c,'label',None) for c in sheet.walk_children()])
            paging=[c for c in sheet.walk_children() if getattr(c,'label',None) in ('< Prev','Next >')]
            self.assertEqual(len(paging),2)
            self.assertTrue(all(c.emoji is None for c in paging))
            source=w.Card(10,1)
            for _ in range(2):
                card=w.render(source)
                self.assertIn('Back to chores',[getattr(c,'label',None) for c in card.walk_children()])
                claim=next(c for c in card.walk_children() if getattr(c,'label',None)=='Claim')
                self.assertEqual(str(claim.emoji),'✋')
            wrong=Interaction(20);await self.activate(card,'Claim',wrong)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            event=Interaction();await self.activate(card,'Claim',event)
            self.assertEqual(w.ownership(1)[0],'10')
            event2=Interaction();await self.activate(self.rendered(event),'Done',event2)
            done=self.rendered(event2)
            text=' '.join(c.content for c in done.walk_children() if isinstance(c,discord.ui.TextDisplay))
            self.assertIn('Done — nice work!',text)
            self.assertNotIn('completed quest #',text)
            warning=w.render(w.Card(10,1,notice='This chore changed. Review the refreshed card.'))
            self.assertTrue(any('This chore changed.' in c.content for c in warning.walk_children() if isinstance(c,discord.ui.TextDisplay)))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(1,))
            event=Interaction();await self.activate(done,'↶ Undo',event)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(0,))
            self.assertLessEqual(sheet.total_children_count,40)

    async def test_settings_back_restores_origin_and_quiet_undo_selects_latest_action(self):
        w=self.ui.workspace
        source=w.Chores(10,mode='today',query='bathroom',who='mine')
        panel=w.render(source);event=Interaction();await self.activate(panel,'⚙',event)
        settings=self.rendered(event)
        for view in (settings.source,w.recovery.restore(10,w.recovery.bookmark(settings.source),None)):
            event=Interaction();await self.activate(w.render(view),'Back',event)
            self.assertEqual(self.rendered(event).source.state,source.state)
        with self.clock('2026-10-23T09:00:00'):
            card=w.render(w.Card(10,1));event=Interaction();await self.activate(card,'Claim',event)
            event2=Interaction();await self.activate(self.rendered(event),'Done',event2)
            done=self.rendered(event2)
            self.assertEqual(sum(getattr(c,'label',None)=='↶ Undo' for c in done.walk_children()),1)
            self.assertEqual(done.children[-1].accessory.label,'↶ Undo')
        with self.clock('2026-10-23T09:01:00'):
            w.skip_occurrence(10,2,self.ui.snapshot(2))
            panel=w.render(w.Card(10,2))
            self.assertEqual(sum(getattr(c,'label',None)=='↶ Undo' for c in panel.walk_children()),1)
            self.assertIn('Skipped',panel.children[-1].children[0].content)
            self.assertEqual(panel.children[-1].accessory.style,discord.ButtonStyle.secondary)
            wrong=Interaction(20);await self.activate(panel,'↶ Undo',wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            event=Interaction();await self.activate(panel,'↶ Undo',event)
            card=self.rendered(event)
            self.assertIn('Done',card.children[-1].children[0].content)
            event=Interaction();await self.activate(card,'↶ Undo',event)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(0,))

    async def test_compact_advanced_menu_rejects_invalid_choice_and_wrong_account(self):
        w=self.ui.workspace
        panel=w.render(w.Card(10,1))
        more=panel
        picker=next(c for c in more.walk_children() if isinstance(c,discord.ui.Select))
        before=self.db.execute('SELECT * FROM quests').fetchall()
        for value in ('-1','999','invalid'):
            picker._values=[value];event=Interaction()
            await picker.callback(event)
            self.assertIn('Choose an action',str(event.response.payload[0]))
        picker._values=['0'];event=Interaction(20)
        await picker.callback(event)
        self.assertTrue(event.response.payload[1]['ephemeral'])
        self.assertEqual(self.db.execute('SELECT * FROM quests').fetchall(),before)

    async def test_compact_screen_headers_and_native_preferences_preserve_private_actions(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-23T09:00:00'):
            sources=[w.Dashboard(10),w.Chores(10),w.Chores(10,query='no match'),w.Browse(10),w.Browse(10,'pickup'),w.Card(10,1),w.PersonalSettings(10),w.ListLength(10),w.Notifications(10),p.Reminders(10),w.Points(10),w.Trips(10),w.Guide(10)]
            for source in sources:
                panel=w.render(source)
                labels=[c.label for c in panel.walk_children() if getattr(c,'label',None)]
                self.assertEqual(labels[:4],['🏠','↻','⚙','?'])
                self.assertLessEqual(panel.total_children_count,40)
                panel.to_components()
            settings=w.render(w.ListLength(10))
            picker=next(c for c in settings.walk_children() if isinstance(c,discord.ui.Select))
            picker._values=['2'];event=Interaction();await picker.callback(event)
            self.assertEqual(w.page_size(10),2)
            card=w.render(w.Card(10,1))
            labels=[getattr(c,'label',None) for c in card.walk_children()]
            for label in ('Claim','Skip','Need help'):self.assertIn(label,labels)
            wrong=Interaction(20);await self.activate(card,'Claim',wrong)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            event=Interaction();await self.activate(card,'Claim',event)
            self.assertEqual(w.ownership(1)[0],'10')
            current=self.rendered(event);event=Interaction();await self.activate(current,'Done',event)
            done=self.rendered(event)
            undo=next(c for c in done.walk_children() if str(getattr(c,'label','')).startswith('↶ Undo'))
            self.assertIs(undo,done.children[-1].accessory)
            await undo.callback(Interaction())
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(0,))

    async def test_quick_claim_attention_single_occurrence_stale_and_private(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            panel=w.render(w.Chores(10,who='attention'))
            row=next(r for r in self.calendar_sections(panel) if 'Fill dishwasher' in r.children[0].content)
            claim=row.accessory
            wrong=Interaction(20);await claim.callback(wrong)
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            event=Interaction();await claim.callback(event)
            self.assertIsInstance(self.rendered(event).source,w.Chores)
            self.assertEqual(w.ownership(1)[0],'10')
            self.assertFalse(self.db.execute('SELECT * FROM week_signups').fetchall())
            self.assertFalse(self.db.execute('SELECT * FROM repeating_signups').fetchall())
            await claim.callback(Interaction(20))
            self.assertEqual(w.ownership(1)[0],'10')
            await claim.callback(Interaction())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM claims WHERE quest_id=1').fetchone(),(1,))
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())

    async def test_quick_done_entry_completion_checklist_and_double_tap(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=1");self.db.commit()
            panel=w.render(w.Chores(10));event=Interaction();await self.activate(panel,'Quick Done',event)
            quick=self.rendered(event)
            self.assertIsInstance(quick.source,w.QuickList)
            self.assertEqual(quick.source.mode,'done')
            done=next(c.accessory for c in quick.walk_children() if isinstance(c,discord.ui.Section) and 'Fill dishwasher' in c.children[0].content)
            wrong=Interaction(20);await done.callback(wrong)
            self.assertFalse(self.db.execute('SELECT * FROM completion_log').fetchall())
            event=Interaction();await done.callback(event)
            await done.callback(Interaction())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log WHERE quest_id=1').fetchone(),(1,))
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))

    async def test_quick_done_am_dishwasher_checklist_payload_and_completion(self):
        w=self.ui.workspace
        planning=self.ui.planning
        with self.clock('2026-12-01T10:52:00'):
            self.db.execute("UPDATE quests SET frequency='daily-am',assigned_to='10' WHERE id=1")
            self.db.commit()
            steps=('Load dishes','Add detergent','Start dishwasher')
            planning.save_plan(1,'', '\n'.join(steps),planning.plan(1))
            event=Interaction()
            await self.activate(w.render(w.Chores(10)),'Quick Done',event)
            quick=self.rendered(event)
            event=Interaction()
            dishwasher=next(section for section in quick.walk_children()
                            if isinstance(section,discord.ui.Section) and 'Fill dishwasher' in section.children[0].content)
            await dishwasher.accessory.callback(event)
            panel=self.rendered(event)
            self.assertFalse(self.db.execute('SELECT id FROM completion_log').fetchall())
            for index,step in enumerate(steps):
                components=panel.to_components()
                wire_rows=[row for row in components if row.get('type')==1]
                wire_rows.extend(row for container in components for row in container.get('components',[]) if row.get('type')==1)
                wire_buttons={item.get('label'):item for row in wire_rows for item in row['components']}
                self.assertEqual([wire_buttons[name]['emoji']['name'] for name in steps],
                                 ['✅']*index+['⬜']*(len(steps)-index))
                event=Interaction()
                await self.activate(panel,step,event)
                self.assertFalse(event.response.acknowledged)
                self.assertIsNone(event.result)
                panel=self.rendered(event)
            self.assertTrue(planning.complete(1))
            event=Interaction()
            await self.activate(panel,'Done',event)
            self.assertEqual(self.db.execute('SELECT quest_id,user_id FROM completion_log').fetchall(),[(1,'10')])
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(5,))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))

    async def test_checklist_tap_defers_while_waiting_for_mutation_lock(self):
        w=self.ui.workspace
        planning=self.ui.planning
        with self.clock('2026-12-01T10:52:00'):
            planning.save_plan(2,'','First step\nSecond step',planning.plan(2))
            panel=w.render(planning.Checklist(10,2))
            event=Interaction()
            acknowledged=asyncio.Event()
            original_defer=event.response.defer

            async def defer():
                await original_defer()
                acknowledged.set()

            event.response.defer=defer
            async with self.ui.mutation_lock:
                tap=asyncio.create_task(self.activate(panel,'First step',event))
                await asyncio.wait_for(acknowledged.wait(),timeout=3)
                self.assertEqual(planning.checked(2),set())
                self.assertIsNone(event.result)
            await tap
            self.assertEqual(planning.checked(2),{0})
            self.assertIsNone(event.response.wire_payload)
            self.assertIsNotNone(event.result)
            self.assertFalse(self.db.execute('SELECT id FROM completion_log').fetchall())

    async def test_channel_roster_new_accounts_and_separate_defaults(self):
        w=self.ui.workspace
        members=[SimpleNamespace(id=n,bot=n==60,display_name='Same name') for n in (10,20,30,40,50,60,70)]
        channel=SimpleNamespace(members=members,permissions_for=lambda m:SimpleNamespace(view_channel=m.id!=70,read_message_history=True))
        guild=SimpleNamespace(id=1,get_channel=lambda cid:channel if cid==2 else None,get_member=lambda uid:next((m for m in members if m.id==uid),None))
        self.db.execute("INSERT INTO users(id,points,streak) VALUES('20',90,3)");self.db.commit()
        source=w.Trips(10,guild)
        self.assertEqual({r[0] for r in self.db.execute('SELECT id FROM users')},{'10','20','30','40','50'})
        self.assertEqual(self.db.execute("SELECT points,streak FROM users WHERE id='20'").fetchone(),(90,3))
        w.Trips(10,guild)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM users').fetchone(),(5,))
        a=self.ui.attendance
        with self.clock('2026-10-21T09:00:00'):
            a.set_defaults(10,['20'],'away',[],a.defaults_snapshot(['20']),self.ui.timing.now())
            for uid in ('10','30','40','50'):self.assertTrue(a.at(uid,self.ui.timing.now()))
            self.assertFalse(a.at('20',self.ui.timing.now()))
        self.assertFalse(self.db.execute('SELECT * FROM reminder_settings').fetchall())
        w.render(source).to_components()

    async def test_manage_catalog_archive_direct_and_preserves_return_scope(self):
        w=self.ui.workspace
        source=w.Chores(10,mode='all',who='everyone',query='dishwasher')
        panel=w.render(source)
        event=Interaction();await self.activate(panel,'Archive chore',event)
        archive=self.rendered(event)
        self.assertIsInstance(archive.source,self.ui.RemoveChoreView)
        self.assertFalse(self.ui.is_archived(1))
        wrong=Interaction(20);await self.activate(panel,'Archive chore',wrong)
        self.assertTrue(wrong.response.payload[1]['ephemeral'])
        panel.to_components();self.assertLessEqual(panel.total_children_count,40)

    async def test_today_details_direct_card_for_dated_and_twice_daily(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T10:00:00'):
            self.db.execute('UPDATE quests SET frequency=? WHERE id=1',('twice-daily',));self.db.commit()
            source=self.ui.planning.Day(10,self.ui.timing.now().date(),guild=Interaction().guild)
            panel=w.render(source)
            details=self.calendar_sections(panel)[0].accessory
            event=Interaction();await details.callback(event)
            card=self.rendered(event)
            self.assertIsInstance(card.source,w.Card)
            self.assertFalse(any(getattr(c,'label',None)=='Open current chore' for c in card.walk_children()))
            self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            event=Interaction();await self.activate(card,'Back',event)
            restored=self.rendered(event).source
            self.assertIsInstance(restored,self.ui.planning.Day)
            self.assertEqual(restored.day,source.day)

    async def test_combined_chores_views_header_filters_recovery_and_private_controls(self):
        w=self.ui.workspace
        with self.clock('2026-10-22T09:00:00'):
            source=w.Chores(10,mode='all',who='mine',query='bathroom')
            self.assertEqual([entry[1][0] for entry in source.entries],[2])
            self.assertEqual(w.recovery.restore(10,w.recovery.bookmark(source),None).state,source.state)
            panel=w.render(w.Chores(10));event=Interaction();await self.activate(panel,'⚙',event)
            self.assertIsInstance(self.rendered(event).source,w.PersonalSettings)
            event=Interaction();await self.activate(panel,'Other dates',event)
            self.assertIsInstance(self.rendered(event).source,w.Chores)
            self.assertEqual(self.rendered(event).source.state['mode'],'date')
            event=Interaction();await self.activate(panel,'Manage chores',event)
            catalog=self.rendered(event)
            picker=next(c for c in catalog.walk_children() if isinstance(c,discord.ui.Select))
            picker._values=['0'];event=Interaction();await picker.callback(event)
            modal=event.response.payload
            self.assertIsInstance(modal,self.ui.EditChoreModal)
            modal.name._value='Updated from catalog'
            wrong=Interaction(20);await modal.on_submit(wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            event=Interaction();await modal.on_submit(event)
            self.assertIsInstance(self.rendered(event).source,w.Chores)
            self.assertEqual(self.rendered(event).source.state['mode'],'all')
            self.assertEqual(self.db.execute('SELECT name FROM quests WHERE id=?',(modal.quest_id,)).fetchone()[0],'Updated from catalog')
            self.assertEqual(self.rendered(event).source.state['page'],catalog.source.state['page'])

    async def test_page_templates_named_profiles_common_navigation_and_context_help(self):
        from chore_pages import PageKind
        w=self.ui.workspace;p=self.ui.planning
        sources=[(w.Browse(10,'pickup'),PageKind.LIST),(w.Manage(10),PageKind.LIST),
                 (w.Card(10,1),PageKind.DETAIL),(p.Day(10,self.ui.timing.now().date()),PageKind.CALENDAR),
                 (p.Reminders(10),PageKind.FORM),(w.Guide(10),PageKind.HELP),
                 (w.Confirm(10,'Confirm example','Nothing saved',AsyncMock(),lambda:w.Dashboard(10)),PageKind.CONFIRM)]
        for source,kind in sources:
            panel=w.render(source)
            self.assertEqual(panel.page_spec.kind,kind)
            self.assertTrue(panel.page_spec.title)
            nav=panel.layout_plan.slots['navigation']
            self.assertLessEqual(len(nav),1)
            labels=[button.label for row in nav for button in row.children]
            self.assertIn(labels,([],['Back']))
            self.assertEqual(sum(getattr(button,'label',None)=='?' for button in panel.walk_children()),1)
            self.assertIsInstance(panel.children[0],(discord.ui.TextDisplay,discord.ui.Section))
            self.assertEqual(next(c for c in panel.walk_children() if getattr(c,'label',None)=='?').label,'?')
            self.assertLessEqual(panel.total_children_count,40)
            self.assertEqual(panel.total_children_count,panel.layout_plan.component_count)
            self.assertFalse(await panel.interaction_check(Interaction(20)))
            panel.to_components()

    async def test_page_templates_advanced_screens_keep_protected_actions_and_expired_recovery(self):
        w=self.ui.workspace
        with self.clock('2026-10-21T09:00:00'):
            panel=w.render(w.Card(10,2))
            wrong=Interaction(20);await self.activate(panel,'Completion history',wrong)
            self.assertTrue(wrong.response.payload[1]['ephemeral'])
            event=Interaction();await self.activate(panel,'Completion history',event)
            self.assertIsInstance(event.response.payload['view'],w.History)
            event=Interaction();await self.activate(panel,'Edit chore',event)
            self.assertIsInstance(event.response.payload['view'],self.ui.EditChoreView)
            panel=w.render(w.Card(10,2));w.recovery.live.clear()
            event=Interaction();await self.activate(panel,'Edit chore',event)
            self.assertIsInstance(event.response.payload['view'],w.Card)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))

    async def test_page_templates_chore_name_always_details_future_date_is_explicit(self):
        w=self.ui.workspace
        with self.clock('2026-10-20T10:00:00'):
            for tab in ('due','week','next','upcoming','all'):
                panel=w.render(w.Browse(10,'pickup',tab=tab))
                rows=self.chore_button_rows(panel)
                if not rows:continue
                event=Interaction();await rows[0].children[0].callback(event)
                self.assertIsInstance(event.response.payload['view'],w.Card)
                self.assertEqual(event.response.payload['view'].recovery_context['offset'],int(tab=='next'))
                self.assertFalse(self.db.execute('SELECT * FROM claims').fetchall())
            panel=w.render(w.Browse(10,'pickup',tab='next'))
            choose=next(button for button in panel.walk_children() if getattr(button,'label',None)=='Choose date')
            event=Interaction();await choose.callback(event)
            self.assertIsInstance(event.response.payload['view'],w.OccurrenceDates)



    async def test_home_overview_statuses_paging_change_and_back(self):
        w=self.ui.workspace;a=self.ui.attendance;guild=Interaction().guild
        with self.clock('2026-10-22T10:00:00'):
            now=self.ui.timing.now()
            a.set_defaults(10,['20'],'away',[],a.defaults_snapshot(['20']),now)
            a.set_defaults(10,['30'],'home',[],a.defaults_snapshot(['30']),now)
            a.add(30,'2026-10-22','2026-10-22','away')
            for uid in ('40','50','60','70'):
                a.set_defaults(10,[uid],'home',[],a.defaults_snapshot([uid]),now)
            before=self.db.total_changes
            source=w.Trips(10,guild);panel=w.render(source)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            self.assertIn('5 Home · 2 Away',source.embed.description)
            statuses={uid:field.value for uid,field in zip(source.people_details,source.embed.fields)}
            self.assertIn('🟢 Home',statuses['10'])
            self.assertIn('🔴 Away',statuses['20'])
            self.assertIn('Date override: away',statuses['30'])
            self.assertEqual(len(source.people_details),5)
            event=Interaction();await self.activate(panel,'Next >',event)
            next_panel=self.rendered(event);self.assertEqual(next_panel.source.recovery_context['page'],1)
            self.assertEqual(set(source.people_details+next_panel.source.people_details),{'10','20','30','40','50','60','70'})
            self.assertLessEqual(len(list(next_panel.walk_children())),40)
            denied=Interaction(99);await self.activate(next_panel,'Change',denied)
            self.assertIsNone(denied.result)
            event=Interaction();await self.activate(next_panel,'Change',event)
            selected=self.rendered(event)
            self.assertEqual(selected.source.people,[next_panel.source.people_details[0]])
            self.assertEqual(selected.source.recovery_context['roster_page'],1)
            event=Interaction();await self.activate(selected,'Back',event)
            self.assertEqual(self.rendered(event).source.recovery_context['page'],1)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))
            self.assertFalse(a.at(20,now));self.assertFalse(a.at(30,now))

    async def test_home_overview_includes_assigned_person_and_viewer_without_points(self):
        w=self.ui.workspace
        self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=2");self.db.commit()
        with self.clock('2026-10-22T10:00:00'):
            view=w.Trips(10,Interaction().guild)
            self.assertEqual(set(view.people_details),{'10','20'})
            self.assertTrue(all('Home' in field.value for field in view.embed.fields))
            self.assertEqual({field.name for field in view.embed.fields},{'Person 10','Person 20'})
            self.assertEqual(w.Trips(10,page=999).recovery_context['page'],0)



    async def test_attention_inline_details_replace_bottom_chore_buttons(self):
        w=self.ui.workspace
        with self.clock('2026-10-22T10:00:00'):
            for n in range(8):self.ui.create_chore(f'Attention row {n}','one-time','5','')
            source=w.Attention(10,Interaction().guild,page=1);panel=w.render(source)
            sections=[item for item in panel.walk_children() if isinstance(item,discord.ui.Section) and getattr(item.accessory,'label',None)=='Details']
            self.assertEqual(len(sections),len(source.attention_details))
            self.assertEqual(len(sections),len(source.embed.fields))
            self.assertLessEqual(len(list(panel.walk_children())),40)
            names={r[0][1] for r in source.entries}
            self.assertFalse(any(getattr(item,'label',None) in names for item in panel.walk_children()))
            event=Interaction(99);await sections[0].accessory.callback(event)
            self.assertIsNone(event.result)
            event=Interaction();await sections[0].accessory.callback(event)
            card=self.rendered(event)
            self.assertIsInstance(card.source,w.Card)
            self.assertEqual(card.source.qid,source.attention_details[0])
            event=Interaction();await self.activate(card,'Back',event)
            self.assertEqual(self.rendered(event).source.page,1)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))


    async def test_removed_chores_readable_list_native_restore_dropdown(self):
        w=self.ui.workspace
        await self.ui.RemoveChoreView(10,selected=1).act(Interaction())
        source=w.adapt(self.ui.RemoveChoreView(10,removed=True),10,lambda:w.Manage(10))
        panel=w.render(source)
        self.assertIn('Fill dishwasher',source.embed.fields[0].value)
        pickers=[c for c in panel.walk_children() if isinstance(c,discord.ui.Select)]
        self.assertEqual(len(pickers),1)
        self.assertEqual(pickers[0].placeholder,'Choose a chore to restore…')
        self.assertFalse(any(getattr(c,'label',None)=='Fill dishwasher' for c in panel.walk_children()))
        event=Interaction();pickers[0]._values=['1'];await pickers[0].callback(event)
        selected=self.rendered(event)
        self.assertTrue(self.ui.is_archived(1))
        self.assertTrue(any(getattr(c,'label',None)=='Restore' for c in selected.walk_children()))
        await self.activate(selected,'Restore',Interaction())
        self.assertFalse(self.ui.is_archived(1))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM completion_log').fetchone(),(0,))


    async def test_bottom_undo_done_immediate_private_atomic_and_repeat_safe(self):
        w=self.ui.workspace
        with self.clock('2026-10-22T10:00:00'):
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            before=self.db.execute("SELECT points,streak,last_completed FROM users WHERE id='10'").fetchone()
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            card=w.render(w.Card(10,1))
            self.assertFalse(any(getattr(c,'label',None)=='Undo completion' for c in card.walk_children()))
            self.assertEqual(sum(str(getattr(c,'label','')).startswith('↶ Undo') for c in card.walk_children()),1)
            panel=w.render(w.Browse(10,'mine'))
            undo=next(c for c in panel.walk_children() if str(getattr(c,'label','')).startswith('↶ Undo'))
            denied=Interaction(20);await undo.callback(denied)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))
            event=Interaction();await asyncio.gather(undo.callback(event),undo.callback(Interaction()))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(0,))
            self.assertEqual(self.db.execute("SELECT points,streak,last_completed FROM users WHERE id='10'").fetchone(),before or (0,0,None))
            self.assertIsNotNone(self.db.execute('SELECT undone_at FROM completion_log WHERE id=1').fetchone()[0])
            self.assertIsInstance(self.rendered(event).source,w.Browse)
            self.assertFalse(any(str(getattr(c,'label','')).startswith('↶ Undo') for c in self.rendered(event).walk_children()))

    async def test_bottom_undo_done_revalidates_after_points_change(self):
        w=self.ui.workspace
        with self.clock('2026-10-22T10:00:00'):
            await self.ui.PersonalView(10,selected=1).act(Interaction(),'claim')
            await self.ui.PersonalView(10,'mine',selected=1).act(Interaction(),'done')
            panel=w.render(w.Card(10,1))
            undo=next(c for c in panel.walk_children() if str(getattr(c,'label','')).startswith('↶ Undo'))
            self.db.execute("UPDATE users SET points=points+10 WHERE id='10'");self.db.commit()
            event=Interaction();await undo.callback(event)
            self.assertIn('changed',self.rendered(event).notice)
            self.assertEqual(self.db.execute("SELECT points FROM users WHERE id='10'").fetchone(),(15,))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))
            self.assertIsNone(self.ui.undoable_completion(10))

    async def test_clear_reminder_trade_labels_and_independent_preferences(self):
        w=self.ui.workspace;p=self.ui.planning
        with self.clock('2026-10-22T10:00:00'):
            labels={getattr(c,'label',None) for c in w.render(w.PersonalSettings(10)).walk_children()}
            self.assertTrue(any(label and label.startswith('Chore reminders:') for label in labels));self.assertTrue(any(label and label.startswith('Trade alerts:') for label in labels))
            self.assertNotIn('Notifications',labels);self.assertNotIn('Reminders',labels)
            original=p.settings(10)
            panel=w.render(w.Notifications(10));await self.activate(panel,'Turn trade DMs on',Interaction())
            self.assertEqual(p.settings(10),original)
            self.assertEqual(w.PAGE_TOPICS['Notifications'],'Trade alerts')
            self.assertIn('separate switch',p.Reminders(10).embed.description)
            self.assertIn('not scheduled chore reminders',w.Notifications(10).embed.description)
            self.assertIn('Trade alerts',w.Guide(10,'Trade alerts').embed.title)

    async def test_archive_labels_consistent_on_active_archived_and_dashboard(self):
        w=self.ui.workspace
        for removed,title in ((False,'Archive chore'),(True,'Archived chores')):
            source=self.ui.RemoveChoreView(10,removed=removed)
            self.assertEqual(source.embed.title,title)
            labels={getattr(c,'label',None) for c in source.children}
            self.assertNotIn('Removed chores',labels);self.assertNotIn('Remove chore',labels)
            w.render(w.adapt(source,10))
        selected=self.ui.RemoveChoreView(10,selected=1)
        self.assertTrue(any(getattr(c,'label',None)=='Confirm archive' for c in selected.children))


    async def test_attendance_complete_edit_task_keeps_roster_parent_on_save_and_recovery(self):
        w=self.ui.workspace;a=self.ui.attendance
        with self.clock('2026-10-22T10:00:00'):
            now=self.ui.timing.now()
            for uid in ('20','30','40','50','60','70'):
                a.set_defaults(10,[uid],'home',[],a.defaults_snapshot([uid]),now)
            panel=w.render(w.Trips(10,Interaction().guild,page=1))
            event=Interaction();await self.activate(panel,'Change',event)
            selected=self.rendered(event);uid=selected.source.people[0]
            event=Interaction();await self.activate(selected,'Usual schedule',event)
            editor=self.rendered(event)
            self.assertEqual(editor.source.recovery_context['roster_page'],1)
            token=editor.recovery_token;w.recovery.live.clear()
            event=Interaction();await w.recovery.route(event,token,'r')
            recovered=self.rendered(event)
            self.assertEqual(recovered.source.recovery_context['roster_page'],1)
            event=Interaction();await self.activate(recovered,'Away every day',event)
            changed=self.rendered(event)
            event=Interaction();await self.activate(changed,'Save usual schedule',event)
            saved=self.rendered(event)
            self.assertFalse(a.at(uid,now))
            self.assertEqual(saved.source.recovery_context['roster_page'],1)
            event=Interaction();await self.activate(saved,'Back',event)
            roster=self.rendered(event)
            self.assertEqual(roster.source.recovery_context['page'],1)
            states={uid:f.value for uid,f in zip(roster.source.people_details,roster.source.embed.fields)}
            self.assertIn('Away',states[uid])


    async def test_final_polish_help_matches_visible_card_and_attention_controls(self):
        w=self.ui.workspace
        for source,words in ((w.Card(10,1),('Actions','signups','Back to chores','Undo')), (w.Attention(10),('Overdue','Needs someone','Blocked','Details'))):
            panel=w.render(source);help_button=next(c for c in panel.walk_children() if getattr(c,'label',None)=='?')
            event=Interaction();await help_button.callback(event)
            help_view=self.rendered(event).source
            for word in words:self.assertIn(word,help_view.embed.description)
            event=Interaction();await self.activate(w.render(help_view),'Back',event)
            self.assertIsInstance(self.rendered(event).source,type(source))
        card=w.render(w.Card(10,1))
        labels=[getattr(c,'label',None) for c in card.walk_children()]
        self.assertLess(labels.index('Claim'),labels.index('Skip'))
        self.assertLess(labels.index('Skip'),labels.index('Need help'))
        self.assertNotIn('Claim → Just this occurrence',w.Guide(10,'Pick up a chore').embed.description)
        self.assertIn('↶ Undo',w.Guide(10,'Undo a mistake').embed.description)
        self.assertNotIn('More actions',w.Guide(10,'Schedules and missed chores').embed.description)

    async def test_morning_triage_is_owner_only_and_advances_one_item_per_choice(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        with self.clock('2026-11-18T06:00:00'):
            self.db.execute("INSERT INTO quests(name,frequency,points) VALUES('Second chore','daily',3)");self.db.commit()
            view=p.MorningTriage()
            self.assertIn('1 of 2',view.embed.title)
            claim=next(c for c in view.children if getattr(c,'label',None)=='Claim')
            denied=Interaction(10);await claim.callback(denied)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE status!='pending'").fetchone(),(0,))
            event=Interaction(owner);await claim.callback(event)
            next_view=event.result['view']
            self.assertIn('2 of 2',next_view.embed.title)
            self.assertEqual(self.ui.workspace.ownership(1),(str(owner),'dated'))
            self.assertEqual(self.db.execute("SELECT status FROM morning_triage_items ORDER BY position LIMIT 1").fetchone(),('claimed',))

    async def test_away_saved_owner_releases_current_occurrence_for_household_claim(self):
        w=self.ui.workspace;day='2026-11-18'
        with self.clock(day+'T09:00:00'):
            week=self.ui.week_key()
            self.ui.attendance.add(20,day,day,'away','Trip')
            for scope in ('assignment','week','occurrence'):
                with self.subTest(scope=scope):
                    self.db.execute('DELETE FROM dated_occurrences WHERE quest_id=1')
                    self.db.execute('DELETE FROM dated_occurrence_changes WHERE quest_id=1')
                    self.db.execute('DELETE FROM claims WHERE quest_id=1')
                    self.db.execute('DELETE FROM week_signups WHERE quest_id=1')
                    self.db.execute('UPDATE quests SET assigned_to=NULL,completed=0 WHERE id=1')
                    if scope=='assignment':self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=1")
                    elif scope=='week':self.db.execute('INSERT INTO week_signups VALUES(?,?,?)',(1,week,'20'))
                    else:self.db.execute("INSERT INTO claims VALUES(1,'20')")
                    self.db.commit()
                    self.assertEqual(w.raw_ownership(1)[0],'20')
                    self.assertEqual(w.ownership(1),(None,None))
                    self.assertTrue(self.ui.timing.ready(1))
                    pickup=w.Browse(10,'pickup','due')
                    self.assertIn(1,[q[0] for q in pickup.entries])
                    send=AsyncMock()
                    event=Interaction(10)
                    context=SimpleNamespace(author=event.user,guild=event.guild,send=send)
                    await self.app.bot.get_command('claim').callback(context,1)
                    self.assertIn('saved owner remains assigned',send.await_args.args[0])
                    self.assertEqual(w.ownership(1),('10','dated'))
                    self.assertFalse(self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchall())
                    if scope=='assignment':self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=1').fetchone(),('20',))
                    if scope=='week':self.assertEqual(self.db.execute('SELECT user_id FROM week_signups WHERE quest_id=1').fetchone(),('20',))

    async def test_away_owner_override_expires_and_saved_assignment_returns_when_home(self):
        w=self.ui.workspace
        self.db.execute("UPDATE quests SET assigned_to='20' WHERE id=1");self.db.commit()
        with self.clock('2026-11-18T09:00:00'):
            self.ui.attendance.add(20,'2026-11-18','2026-11-18','away','Trip')
            send=AsyncMock();event=Interaction(10)
            await self.app.bot.get_command('claim').callback(SimpleNamespace(author=event.user,guild=event.guild,send=send),1)
            self.assertEqual(w.ownership(1),('10','dated'))
        with self.clock('2026-11-19T09:00:00'):
            self.assertEqual(w.ownership(1),('20','assignment'))

    async def test_open_morning_sort_adds_newly_released_due_chore_once(self):
        p=self.ui.planning;day=datetime(2026,11,18).date()
        with self.clock('2026-11-18T06:00:00'):
            self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
            p.MorningTriage(day)
            self.assertEqual(self.db.execute('SELECT quest_id FROM morning_triage_items ORDER BY position').fetchall(),[(1,)])
            self.db.execute("UPDATE quests SET completed=0,frequency='daily',assigned_to='20' WHERE id=2");self.db.commit()
            self.ui.attendance.add(20,'2026-11-18','2026-11-18','away','Trip')
            p.MorningTriage(day);p.MorningTriage(day)
            self.assertEqual(self.db.execute('SELECT quest_id FROM morning_triage_items ORDER BY position').fetchall(),[(1,),(2,)])

    async def test_morning_triage_waits_for_both_completion_and_eight_am_then_posts_once(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        guild=SimpleNamespace(id=1,get_member=lambda uid:SimpleNamespace(display_name=f'Person {uid}'))
        channel=SimpleNamespace(id=2,guild=guild,send=AsyncMock(return_value=SimpleNamespace(id=700)))
        with patch.object(self.app.bot,'get_channel',return_value=channel):
            with self.clock('2026-11-18T06:00:00'):
                view=p.MorningTriage();claim=next(c for c in view.children if getattr(c,'label',None)=='Claim')
                await claim.callback(Interaction(owner))
                self.assertFalse(await p.publish_morning_summary());channel.send.assert_not_awaited()
            with self.clock('2026-11-18T08:00:00'):
                self.assertTrue(await p.publish_morning_summary())
                self.assertFalse(await p.publish_morning_summary())
        channel.send.assert_awaited_once()
        text=channel.send.call_args.args[0]
        self.assertIn('Today’s chores',text);self.assertIn('Fill dishwasher',text)
        self.assertEqual(self.db.execute('SELECT shared_status FROM morning_triage_days').fetchone(),('sent',))

    async def test_send_today_list_from_completed_morning_review(self):
        planning=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        guild=SimpleNamespace(id=1,get_member=lambda uid:SimpleNamespace(display_name=f'Person {uid}'))
        channel=SimpleNamespace(id=2,guild=guild,send=AsyncMock(return_value=SimpleNamespace(id=702)))
        with self.clock('2026-11-18T06:00:00'),patch.object(self.app.bot,'get_channel',return_value=channel):
            review=planning.MorningTriage()
            await next(c for c in review.children if c.label=='Keep').callback(Interaction(owner))
            dm=planning.MorningTriage()
            batch=planning.MorningBatch(owner,guild=guild)
            dm_send=next(c for c in dm.children if c.label=='Send today’s list')
            batch_send=next(c for c in batch.children if c.label=='Send today’s list')
            await dm_send.callback(Interaction(20))
            channel.send.assert_not_awaited()
            await dm_send.callback(Interaction(owner))
            channel.send.assert_awaited_once()
            self.assertIn('Fill dishwasher',channel.send.call_args.args[0])
            self.assertEqual(channel.send.call_args.kwargs['allowed_mentions'].to_dict(),{'parse':[]})
        with self.clock('2026-11-18T08:00:00'),patch.object(self.app.bot,'get_channel',return_value=channel):
            self.assertFalse(await planning.publish_morning_summary())
            await batch_send.callback(Interaction(owner))
            self.assertEqual(channel.send.await_count,2)
        with self.clock('2026-11-19T08:00:00'):
            await dm_send.callback(Interaction(owner))
        self.assertEqual(channel.send.await_count,2)

    async def test_morning_triage_after_eight_posts_only_when_last_item_is_sorted(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        guild=SimpleNamespace(id=1,get_member=lambda uid:SimpleNamespace(display_name=f'Person {uid}'))
        channel=SimpleNamespace(id=2,guild=guild,send=AsyncMock(return_value=SimpleNamespace(id=701)))
        with self.clock('2026-11-18T08:30:00'),patch.object(self.app.bot,'get_channel',return_value=channel):
            self.assertFalse(await p.publish_morning_summary())
            view=p.MorningTriage();keep=next(c for c in view.children if getattr(c,'label',None)=='Keep')
            await keep.callback(Interaction(owner))
        channel.send.assert_awaited_once()
        self.assertIn('Fill dishwasher',channel.send.call_args.args[0])
        self.assertEqual(self.db.execute('SELECT completed_at,shared_status FROM morning_triage_days').fetchone()[1],'sent')

    async def test_morning_scheduler_private_dm_and_delivery_records_are_duplicate_safe(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        dm=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=600)))
        with self.clock('2026-11-18T05:59:00'),patch.object(self.app.bot,'get_user',return_value=dm):
            self.assertFalse(await p.send_morning_triage());dm.send.assert_not_awaited()
        with self.clock('2026-11-18T06:00:00'),patch.object(self.app.bot,'get_user',return_value=dm):
            await asyncio.gather(p.send_morning_triage(),p.send_morning_triage())
        dm.send.assert_awaited_once()
        sent=dm.send.call_args.kwargs
        self.assertIsInstance(sent['view'],p.MorningTriage)
        self.assertEqual(self.db.execute('SELECT dm_status,dm_message_id FROM morning_triage_days').fetchone(),('sent','600'))

    async def test_morning_dm_keep_all_finishes_remaining_chores_without_changing_them(self):
        planning=self.ui.planning
        owner=301104023405199361
        dm=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=600)))
        with self.clock('2026-11-18T06:00:00'),patch.object(self.app.bot,'get_user',return_value=dm):
            await planning.send_morning_triage()
            view=dm.send.call_args.kwargs['view']
            self.assertTrue(view.is_persistent())
            keep_all=next(button for button in view.children if button.label=='Keep all')
            await keep_all.callback(Interaction(10))
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items').fetchall(),[('pending',),('pending',)])

            self.db.execute("UPDATE quests SET points=9 WHERE id!=?",(view.qid,));self.db.commit()
            stale=Interaction(owner)
            await keep_all.callback(stale)
            refreshed=stale.result['view']
            self.assertIn('changed',refreshed.embed.description)
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items').fetchall(),[('pending',),('pending',)])

            before=self.db.execute('SELECT * FROM quests ORDER BY id').fetchall()
            event=Interaction(owner)
            await next(button for button in refreshed.children if button.label=='Keep all').callback(event)
            self.assertTrue(event.result['view'].done)
            self.assertIn('2 chores kept',event.result['view'].embed.description)
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items').fetchall(),[('kept',),('kept',)])
            self.assertEqual(self.db.execute('SELECT * FROM quests ORDER BY id').fetchall(),before)
            self.assertEqual(self.db.execute('SELECT shared_status FROM morning_triage_days').fetchone(),('pending',))

    async def test_dashboard_owner_can_rerun_morning_sort_without_replaying_deliveries(self):
        p=self.ui.planning;w=self.ui.workspace;owner=301104023405199361
        with self.clock('2026-11-18T09:00:00'):
            p.ensure_morning_day(datetime(2026,11,18).date())
            self.db.execute("UPDATE morning_triage_items SET status='kept',acted_at='2026-11-18T08:00:00-05:00'")
            self.db.execute("UPDATE morning_triage_days SET dm_status='sent',dm_message_id='600',completed_at='2026-11-18T08:00:00-05:00',shared_status='sent',shared_message_id='700'")
            self.db.commit()
            self.assertEqual(p.reopen_morning_day(10),0)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE status='kept'").fetchone(),(2,))
            self.assertEqual(p.reopen_morning_day(owner),2)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE status='pending'").fetchone(),(2,))
            self.assertEqual(self.db.execute('SELECT dm_status,dm_message_id,shared_status,shared_message_id FROM morning_triage_days').fetchone(),('sent','600','sent','700'))
            labels=[getattr(c,'label',None) for c in w.Dashboard(owner).children]
            self.assertIn('Run morning sort',labels)
            self.assertNotIn('Run morning sort',[getattr(c,'label',None) for c in w.Dashboard(10).children])
            owner_sheet=w.render(w.Chores(owner,Interaction(owner).guild))
            self.assertLessEqual(owner_sheet.total_children_count,40)
            self.assertIn('Run morning sort',[getattr(c,'label',None) for c in owner_sheet.walk_children()])
            other_sheet=w.render(w.Chores(10,Interaction(10).guild))
            self.assertNotIn('Run morning sort',[getattr(c,'label',None) for c in other_sheet.walk_children()])
            panel=w.render(p.MorningBatch(owner,datetime(2026,11,18).date()))
            self.assertLessEqual(panel.total_children_count,40)
            wire_labels=[getattr(c,'label',None) for c in panel.walk_children()]
            self.assertIn('Assign selected',wire_labels);self.assertIn('Skip selected',wire_labels);self.assertIn('One at a time',wire_labels)
            self.assertIn('Keep all',wire_labels)
            self.assertTrue(next(c for c in panel.walk_children() if getattr(c,'label',None)=='Assign selected').disabled)
            batch=p.MorningBatch(owner,datetime(2026,11,18).date(),guild=Interaction(owner).guild)
            one=next(c for c in batch.children if getattr(c,'label',None)=='One at a time')
            interaction=Interaction(owner)
            await one.callback(interaction)
            opened=interaction.response.wire_payload['view']
            self.assertLessEqual(opened.total_children_count,40)
            opened_labels=[getattr(c,'label',None) for c in opened.walk_children()]
            self.assertIn('Claim',opened_labels);self.assertIn('Done',opened_labels);self.assertIn('Reschedule',opened_labels)
            self.assertIn('Back',opened_labels);self.assertIn('🏠',opened_labels)
            first_qid=opened.source.qid
            claim=next(c for c in opened.walk_children() if getattr(c,'label',None)=='Claim')
            claimed=Interaction(owner)
            await claim.callback(claimed)
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items WHERE day=? AND quest_id=?',('2026-11-18',first_qid)).fetchone(),('claimed',))
            next_item=claimed.wire_result['view']
            self.assertIsInstance(next_item.source,p.MorningTriage)
            self.assertNotEqual(next_item.source.qid,first_qid)
            self.assertIn('Claim',[getattr(c,'label',None) for c in next_item.walk_children()])
            selected=w.render(p.MorningBatch(owner,datetime(2026,11,18).date(),selected=(1,2),guild=Interaction(owner).guild))
            self.assertFalse(next(c for c in selected.walk_children() if getattr(c,'label',None)=='Assign selected').disabled)

    async def test_morning_batch_assigns_selected_chores_for_today_only(self):
        p=self.ui.planning;owner=301104023405199361;day=datetime(2026,11,18).date()
        self.db.execute("UPDATE quests SET completed=0,frequency='daily' WHERE id IN (1,2)")
        self.db.execute("UPDATE quests SET assigned_to='10' WHERE id=2")
        self.db.executemany('INSERT OR IGNORE INTO users(id) VALUES(?)',[('10',),('20',)])
        self.db.commit()
        with self.clock('2026-11-18T09:00:00'):
            self.assertEqual(p.reopen_morning_day(owner),2)
            expected={qid:self.ui.snapshot(qid) for qid in (1,2)}
            self.db.execute('UPDATE quests SET points=99 WHERE id=1');self.db.commit()
            self.assertEqual(p.apply_morning_batch(owner,day,(1,2),expected,'assign','20'),(0,'The selected chores changed. Review the refreshed list before trying again.'))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE status='pending'").fetchone(),(2,))
            self.db.execute('UPDATE quests SET points=5 WHERE id=1');self.db.commit()
            expected={qid:self.ui.snapshot(qid) for qid in (1,2)}
            changed,notice=p.apply_morning_batch(owner,day,(1,2),expected,'assign','20')
            self.assertEqual((changed,notice),(2,'2 chores assigned.'))
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items ORDER BY quest_id').fetchall(),[('assigned',),('assigned',)])
            self.assertEqual(self.ui.workspace.ownership(1),('20','dated'))
            self.assertEqual(self.ui.workspace.ownership(2),('20','dated'))
            self.assertEqual(self.db.execute('SELECT assigned_to FROM quests WHERE id=2').fetchone(),('10',))
        with self.clock('2026-11-19T09:00:00'):
            self.assertEqual(self.ui.workspace.ownership(2),('10','assignment'))

    async def test_morning_batch_skip_and_keep_process_multiple_selected_chores(self):
        p=self.ui.planning;owner=301104023405199361;day=datetime(2026,11,18).date()
        self.db.execute("UPDATE quests SET completed=0,frequency='daily' WHERE id=1")
        self.db.execute("UPDATE quests SET completed=0,frequency='one-time' WHERE id=2")
        self.db.commit()
        with self.clock('2026-11-18T09:00:00'):
            p.reopen_morning_day(owner)
            expected={qid:self.ui.snapshot(qid) for qid in (1,2)}
            changed,notice=p.apply_morning_batch(owner,day,(1,2),expected,'skip')
            self.assertEqual((changed,notice),(2,'2 chores skipped.'))
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items ORDER BY quest_id').fetchall(),[('skipped',),('skipped_for_today',)])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM occurrence_skips WHERE quest_id=1').fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=2').fetchone(),(0,))
            self.assertTrue(p.MorningBatch(owner,day).done)
            p.reopen_morning_day(owner)
            expected={qid:self.ui.snapshot(qid) for qid in (2,)}
            self.assertEqual(p.apply_morning_batch(owner,day,(2,),expected,'keep'),(1,'1 chore kept.'))

    async def test_morning_batch_keep_all_keeps_every_remaining_page_without_selection(self):
        p=self.ui.planning;owner=301104023405199361;day=datetime(2026,11,18).date()
        self.db.execute("UPDATE quests SET completed=0,frequency='daily'")
        self.db.executemany("INSERT INTO quests(name,frequency,points) VALUES(?, 'daily', 1)",[(f'Extra chore {n}',) for n in range(9)])
        self.db.commit()
        with self.clock('2026-11-18T07:00:00'):
            self.assertEqual(p.reopen_morning_day(owner),11)
            before=self.db.execute('SELECT id,name,frequency,points,assigned_to,completed FROM quests ORDER BY id').fetchall()
            view=p.MorningBatch(owner,day,guild=Interaction(owner).guild)
            self.assertEqual(len(p.morning_pending(day)),11)
            self.assertLessEqual(self.ui.workspace.render(view).total_children_count,40)
            keep_all=next(c for c in view.children if getattr(c,'label',None)=='Keep all')
            self.assertFalse(keep_all.disabled)
            event=Interaction(owner)
            await keep_all.callback(event)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE day=? AND status='pending'",(day.isoformat(),)).fetchone(),(0,))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE day=? AND status='kept'",(day.isoformat(),)).fetchone(),(11,))
            self.assertEqual(self.db.execute('SELECT id,name,frequency,points,assigned_to,completed FROM quests ORDER BY id').fetchall(),before)
            self.assertIn('complete',event.wire_result['view'].source.embed.title.lower())

    async def test_morning_assign_is_today_only_and_reschedule_preserves_future_owner(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        with self.clock('2026-11-18T06:00:00'):
            expected=self.ui.snapshot(1)
            self.assertIn('Assigned for today',p.assign_morning_occurrence(owner,1,10,expected))
            self.assertEqual(self.ui.workspace.ownership(1),('10','dated'))
            self.assertIsNone(self.db.execute('SELECT assigned_to FROM quests WHERE id=1').fetchone()[0])
        with self.clock('2026-11-19T06:00:00'):
            self.assertEqual(self.ui.workspace.ownership(1),(None,None))

    async def test_morning_assign_supports_due_overdue_and_one_time_chores(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2")
        for frequency in ('weekly','monthly','one-time','monday'):
            self.db.execute('UPDATE quests SET frequency=?,completed=0,assigned_to=NULL WHERE id=1',(frequency,))
            self.db.execute('DELETE FROM chore_timing WHERE quest_id=1')
            self.db.execute('DELETE FROM dated_occurrences WHERE quest_id=1')
            if frequency=='monday':
                self.db.execute("INSERT INTO chore_timing VALUES(1,'2026-11-16T00:00:00-05:00')")
            self.db.commit()
            with self.clock('2026-11-18T06:00:00'):
                expected=self.ui.snapshot(1)
                self.assertIn('Assigned for today',p.assign_morning_occurrence(owner,1,10,expected),frequency)
                self.assertEqual(self.ui.workspace.ownership(1),('10','dated'),frequency)
            with self.clock('2026-11-19T06:00:00'):
                self.assertEqual(self.ui.workspace.ownership(1),(None,None),frequency)

    async def test_morning_assign_dm_uses_household_roster_buttons_for_other_people(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2")
        self.db.executemany('INSERT OR IGNORE INTO users(id) VALUES(?)',[('10',),('20',)])
        self.db.commit()
        members={uid:SimpleNamespace(id=uid,display_name=f'Person {uid}',bot=False) for uid in (10,20,owner)}
        guild=SimpleNamespace(id=1,members=list(members.values()),get_member=lambda uid:members.get(uid),get_channel=lambda cid:None,
            fetch_member=AsyncMock(side_effect=lambda uid:members.get(uid)))
        with self.clock('2026-11-18T06:00:00'),patch.object(self.app.bot,'get_guild',return_value=guild):
            triage=p.MorningTriage();assign=next(c for c in triage.children if getattr(c,'label',None)=='Assign')
            event=Interaction(owner);await assign.callback(event);view=event.response.payload['view']
            self.assertFalse(any(isinstance(c,discord.ui.UserSelect) for c in view.children))
            labels=[getattr(c,'label',None) for c in view.children]
            self.assertIn('Person 10',labels);self.assertIn('Person 20',labels)
            target=next(c for c in view.children if getattr(c,'label',None)=='Person 20')
            event=Interaction(owner);await target.callback(event)
            self.assertEqual(self.ui.workspace.ownership(1),('20','dated'))
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items').fetchone(),('assigned',))

    async def test_morning_done_and_reschedule_use_real_chore_rules_then_finish_queue(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2")
        self.db.execute("INSERT INTO quests(name,frequency,points) VALUES('Move me','daily',3)");self.db.commit()
        with self.clock('2026-11-18T06:00:00'):
            view=p.MorningTriage();self.assertTrue(view.is_persistent())
            done=next(c for c in view.children if getattr(c,'label',None)=='Done')
            event=Interaction(owner);await done.callback(event)
            next_view=event.result['view'];self.assertIn('2 of 2',next_view.embed.title)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT points FROM users WHERE id=?',(str(owner),)).fetchone(),(5,))
            move=next(c for c in next_view.children if getattr(c,'label',None)=='Reschedule')
            event=Interaction(owner);await move.callback(event);modal=event.response.payload
            modal.when._value='2026-11-19';event=Interaction(owner);await modal.on_submit(event)
            self.assertEqual(self.db.execute("SELECT day FROM occurrence_moves WHERE quest_id=(SELECT id FROM quests WHERE name='Move me')").fetchone(),('2026-11-19',))
            self.assertIn('complete',event.response.payload['view'].embed.title.lower())
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM morning_triage_items WHERE status='pending'").fetchone(),(0,))

    async def test_morning_done_credits_saved_away_owner_for_daily_am_chore(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET frequency='daily-am',assigned_to='10',completed=0 WHERE id=1")
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2")
        self.db.commit()
        with self.clock('2026-11-18T06:00:00'):
            self.ui.attendance.add(10,'2026-11-18','2026-11-18','away')
            view=p.MorningTriage()
            self.assertIn('Current owner: <@10>',view.embed.description)
            done=next(c for c in view.children if getattr(c,'label',None)=='Done')
            event=Interaction(owner);await done.callback(event)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(1,))
            self.assertEqual(self.db.execute('SELECT quest_id,user_id,actor_id FROM completion_log').fetchall(),[(1,'10',str(owner))])
            self.assertEqual(self.db.execute("SELECT status FROM morning_triage_items WHERE quest_id=1").fetchone(),('done',))

    async def test_morning_skip_leaves_due_chore_and_owner_unchanged(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET frequency='monthly',assigned_to='10' WHERE id=1")
        self.db.execute('DELETE FROM chore_timing WHERE quest_id=1')
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        with self.clock('2026-11-18T06:00:00'):
            before=(self.db.execute('SELECT * FROM quests WHERE id=1').fetchone(),
                self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchall(),
                self.db.execute('SELECT * FROM dated_occurrences WHERE quest_id=1').fetchall(),
                self.db.execute('SELECT * FROM occurrence_moves WHERE quest_id=1').fetchall(),
                self.db.execute('SELECT * FROM occurrence_skips WHERE quest_id=1').fetchall())
            view=p.MorningTriage();keep=next(c for c in view.children if getattr(c,'label',None)=='Keep')
            self.assertEqual(keep.style,discord.ButtonStyle.secondary)
            event=Interaction(owner);await keep.callback(event)
            after=(self.db.execute('SELECT * FROM quests WHERE id=1').fetchone(),
                self.db.execute('SELECT * FROM claims WHERE quest_id=1').fetchall(),
                self.db.execute('SELECT * FROM dated_occurrences WHERE quest_id=1').fetchall(),
                self.db.execute('SELECT * FROM occurrence_moves WHERE quest_id=1').fetchall(),
                self.db.execute('SELECT * FROM occurrence_skips WHERE quest_id=1').fetchall())
            self.assertEqual(after,before)
            self.assertEqual(self.db.execute('SELECT completed FROM quests WHERE id=1').fetchone(),(0,))
            self.assertEqual(self.ui.workspace.ownership(1),('10','assignment'))
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items').fetchone(),('kept',))
            self.assertIn('Left as is',event.result['view'].embed.description)
            self.assertIn('complete',event.result['view'].embed.title.lower())

    async def test_morning_skip_still_skips_the_current_occurrence(self):
        p=self.ui.planning;owner=301104023405199361
        self.db.execute("UPDATE quests SET completed=1,frequency='one-time' WHERE id=2");self.db.commit()
        with self.clock('2026-11-18T06:00:00'):
            view=p.MorningTriage();skip=next(c for c in view.children if getattr(c,'label',None)=='Skip')
            self.assertEqual(skip.style,discord.ButtonStyle.danger)
            event=Interaction(owner);await skip.callback(event)
            self.assertEqual(self.db.execute('SELECT status FROM morning_triage_items').fetchone(),('skipped',))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM occurrence_skips WHERE quest_id=1').fetchone(),(1,))
            self.assertFalse(self.ui.timing.ready(1))
            self.assertIn('Occurrence skipped',event.result['view'].embed.description)
            self.assertIn('complete',event.result['view'].embed.title.lower())


if __name__ == "__main__":
    unittest.main()

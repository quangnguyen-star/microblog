#!/usr/bin/env python
from datetime import datetime, timedelta
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_migrate import downgrade, upgrade
import sqlalchemy as sa
from app import create_app, db
from app.models import Bookmark, Post, User, bookmarked_post_ids, naive_utcnow
from config import Config

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'migrations')
BOOKMARKS_REVISION = 'd5f9b2c7a3e8'
PARENT_REVISION = 'c4e8a1d3f5b7'

T0 = datetime(2026, 12, 1, 9, 0, 0)


class BookmarkTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'


class BookmarkModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(BookmarkTestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.author = self.add_user('author')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        u = User(username=username, email=username + '@example.com')
        db.session.add(u)
        db.session.commit()
        return u

    def add_post(self, body='hello'):
        p = Post(body=body, author=self.author)
        db.session.add(p)
        db.session.commit()
        return p

    def add_bookmark(self, user, post, timestamp):
        # Bypasses User.bookmark so a test can choose the timestamp.
        b = Bookmark(user=user, post=post, timestamp=timestamp)
        db.session.add(b)
        db.session.commit()
        return b

    def bookmark_rows(self):
        return db.session.scalars(
            sa.select(Bookmark).order_by(Bookmark.id)).all()

    def saved_bodies(self, user):
        return [p.body for p in db.session.scalars(
            user.bookmarked_posts_select())]

    def statements_of(self, func):
        statements = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            result = func()
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        return result, statements

    def test_bookmark_table_columns(self):
        table = db.metadata.tables['bookmark']
        self.assertEqual(set(table.columns.keys()),
                         {'id', 'user_id', 'post_id', 'timestamp'})
        for name in ['id', 'user_id', 'post_id', 'timestamp']:
            self.assertFalse(table.columns[name].nullable, name)
        indexed = {col.name for index in table.indexes
                   for col in index.columns}
        self.assertEqual(indexed, {'user_id', 'post_id'})
        uniques = [c for c in table.constraints
                   if isinstance(c, sa.UniqueConstraint)]
        self.assertEqual([c.name for c in uniques], ['uq_bookmark_user_post'])
        self.assertEqual({col.name for col in uniques[0].columns},
                         {'user_id', 'post_id'})

    def test_foreign_keys_cascade_from_the_post_only(self):
        table = db.metadata.tables['bookmark']
        fks = {fk.parent.name: fk for fk in table.foreign_keys}
        self.assertEqual(set(fks), {'user_id', 'post_id'})
        self.assertEqual(fks['post_id'].target_fullname, 'post.id')
        self.assertEqual(fks['post_id'].ondelete, 'CASCADE')
        self.assertEqual(fks['user_id'].target_fullname, 'user.id')
        self.assertIsNone(fks['user_id'].ondelete)

    def test_post_and_user_tables_are_unchanged(self):
        self.assertEqual(
            set(db.metadata.tables['post'].columns.keys()),
            {'id', 'body', 'timestamp', 'user_id', 'language', 'hidden'})
        self.assertEqual(
            set(db.metadata.tables['user'].columns.keys()),
            {'id', 'username', 'email', 'password_hash', 'about_me',
             'last_seen', 'last_message_read_time', 'token',
             'token_expiration', 'avatar_data', 'avatar_updated_at',
             'is_moderator'})

    def test_second_row_for_same_user_and_post_is_rejected(self):
        u = self.add_user('susan')
        p = self.add_post()
        self.add_bookmark(u, p, T0)
        db.session.add(Bookmark(user=u, post=p, timestamp=T0))
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(len(self.bookmark_rows()), 1)

    def test_bookmark_creates_a_row(self):
        u = self.add_user('susan')
        p = self.add_post()
        before = naive_utcnow()
        self.assertIs(u.bookmark(p), True)
        after = naive_utcnow()
        rows = self.bookmark_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].user_id, rows[0].post_id), (u.id, p.id))
        self.assertTrue(before <= rows[0].timestamp <= after)
        self.assertEqual(rows[0].user, u)
        self.assertEqual(rows[0].post, p)

    def test_bookmark_twice_leaves_one_row_and_keeps_the_timestamp(self):
        u = self.add_user('susan')
        p = self.add_post()
        self.assertIs(u.bookmark(p), True)
        db.session.execute(
            sa.update(Bookmark).values(timestamp=T0)
            .execution_options(synchronize_session=False))
        db.session.commit()
        self.assertIs(u.bookmark(p), False)
        rows = self.bookmark_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].timestamp, T0)

    def test_bookmark_is_per_user_and_per_post(self):
        a = self.add_user('ann')
        b = self.add_user('bob')
        p1 = self.add_post('one')
        p2 = self.add_post('two')
        self.assertIs(a.bookmark(p1), True)
        self.assertIs(b.bookmark(p1), True)
        self.assertIs(a.bookmark(p2), True)
        self.assertEqual(len(self.bookmark_rows()), 3)

    def test_author_may_bookmark_their_own_post(self):
        p = self.add_post()
        self.assertIs(self.author.bookmark(p), True)
        self.assertTrue(self.author.has_bookmarked(p))

    def test_unbookmark_returns_true_once_then_false(self):
        u = self.add_user('susan')
        p = self.add_post()
        u.bookmark(p)
        self.assertIs(u.unbookmark(p), True)
        self.assertEqual(self.bookmark_rows(), [])
        self.assertIs(u.unbookmark(p), False)

    def test_unbookmark_without_a_bookmark_returns_false(self):
        u = self.add_user('susan')
        p = self.add_post()
        self.assertIs(u.unbookmark(p), False)

    def test_unbookmark_touches_only_that_user_and_post(self):
        a = self.add_user('ann')
        b = self.add_user('bob')
        p1 = self.add_post('one')
        p2 = self.add_post('two')
        a.bookmark(p1)
        a.bookmark(p2)
        b.bookmark(p1)
        self.assertIs(a.unbookmark(p1), True)
        remaining = {(r.user_id, r.post_id) for r in self.bookmark_rows()}
        self.assertEqual(remaining, {(a.id, p2.id), (b.id, p1.id)})

    def test_bookmark_again_after_unbookmark_makes_a_new_row(self):
        u = self.add_user('susan')
        p = self.add_post()
        u.bookmark(p)
        u.unbookmark(p)
        self.assertIs(u.bookmark(p), True)
        self.assertEqual(len(self.bookmark_rows()), 1)

    def test_has_bookmarked_is_scoped_to_user_and_post(self):
        a = self.add_user('ann')
        b = self.add_user('bob')
        p1 = self.add_post('one')
        p2 = self.add_post('two')
        self.assertFalse(a.has_bookmarked(p1))
        a.bookmark(p1)
        self.assertIs(a.has_bookmarked(p1), True)
        self.assertIs(a.has_bookmarked(p2), False)
        self.assertIs(b.has_bookmarked(p1), False)
        a.unbookmark(p1)
        self.assertIs(a.has_bookmarked(p1), False)

    def test_bookmarked_posts_select_lists_most_recent_bookmark_first(self):
        u = self.add_user('susan')
        old = self.add_post('old')
        mid = self.add_post('mid')
        new = self.add_post('new')
        # The order follows the bookmark, not the post or the insert order.
        self.add_bookmark(u, mid, T0 + timedelta(hours=1))
        self.add_bookmark(u, new, T0)
        self.add_bookmark(u, old, T0 + timedelta(hours=2))
        self.assertEqual(self.saved_bodies(u), ['old', 'mid', 'new'])

    def test_equal_timestamps_order_by_id_descending(self):
        u = self.add_user('susan')
        first = self.add_post('first')
        second = self.add_post('second')
        third = self.add_post('third')
        for post in [second, third, first]:
            self.add_bookmark(u, post, T0)
        self.assertEqual(self.saved_bodies(u), ['first', 'third', 'second'])

    def test_bookmarked_posts_select_never_includes_another_users_rows(self):
        a = self.add_user('ann')
        b = self.add_user('bob')
        mine = self.add_post('mine')
        theirs = self.add_post('theirs')
        shared = self.add_post('shared')
        a.bookmark(mine)
        a.bookmark(shared)
        b.bookmark(theirs)
        b.bookmark(shared)
        self.assertEqual(sorted(self.saved_bodies(a)), ['mine', 'shared'])
        self.assertEqual(sorted(self.saved_bodies(b)), ['shared', 'theirs'])
        self.assertEqual(self.saved_bodies(self.add_user('cat')), [])

    def test_bookmarked_posts_select_yields_posts_and_paginates(self):
        u = self.add_user('susan')
        for n in range(3):
            self.add_bookmark(u, self.add_post(f'post {n}'),
                              T0 + timedelta(hours=n))
        posts = db.session.scalars(u.bookmarked_posts_select()).all()
        self.assertTrue(all(isinstance(p, Post) for p in posts))
        page = db.paginate(u.bookmarked_posts_select(), page=1, per_page=2,
                           error_out=False)
        self.assertEqual(page.total, 3)
        self.assertEqual([p.body for p in page.items], ['post 2', 'post 1'])

    def test_bookmarked_post_ids_returns_only_the_users_saved_posts(self):
        a = self.add_user('ann')
        b = self.add_user('bob')
        p1, p2, p3 = (self.add_post(n) for n in ['one', 'two', 'three'])
        a.bookmark(p1)
        a.bookmark(p3)
        b.bookmark(p2)
        ids = bookmarked_post_ids(a, [p1.id, p2.id, p3.id])
        self.assertIsInstance(ids, set)
        self.assertEqual(ids, {p1.id, p3.id})
        self.assertEqual(bookmarked_post_ids(a, [p2.id]), set())
        self.assertEqual(bookmarked_post_ids(b, [p1.id, p2.id]), {p2.id})

    def test_bookmarked_post_ids_is_one_query_for_the_whole_page(self):
        u = self.add_user('susan')
        posts = [self.add_post(f'post {n}') for n in range(5)]
        for post in posts[:3]:
            u.bookmark(post)
        post_ids = [p.id for p in posts]
        db.session.refresh(u)
        ids, statements = self.statements_of(
            lambda: bookmarked_post_ids(u, post_ids))
        self.assertEqual(ids, set(post_ids[:3]))
        self.assertEqual(len(statements), 1)
        self.assertIn('IN', statements[0])

    def test_bookmarked_post_ids_accepts_any_iterable(self):
        u = self.add_user('susan')
        p = self.add_post()
        u.bookmark(p)
        self.assertEqual(bookmarked_post_ids(u, iter([p.id])), {p.id})

    def test_bookmarked_post_ids_of_nothing_is_empty_without_a_query(self):
        u = self.add_user('susan')
        u.bookmark(self.add_post())
        for nothing in ([], (), iter([]), set()):
            ids, statements = self.statements_of(
                lambda: bookmarked_post_ids(u, nothing))
            self.assertEqual(ids, set())
            self.assertIsInstance(ids, set)
            self.assertEqual(statements, [])

    def test_losing_a_duplicate_insert_race_leaves_one_row(self):
        u = self.add_user('susan')
        p = self.add_post()
        real = User.has_bookmarked
        calls = []

        def racing(user, post):
            # Another request commits its first save between our lookup and
            # our insert, so this one has to lose the race gracefully.
            calls.append(post.id)
            found = real(user, post)
            if len(calls) == 1:
                db.session.add(Bookmark(user=user, post=post, timestamp=T0))
                db.session.commit()
            return found

        with mock.patch.object(User, 'has_bookmarked', racing):
            created = u.bookmark(p)
        self.assertIs(created, False)
        self.assertGreaterEqual(len(calls), 1)
        rows = self.bookmark_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].timestamp, T0)
        self.assertIs(u.has_bookmarked(p), True)
        self.assertIs(u.unbookmark(p), True)

    def test_an_integrity_error_without_a_row_is_not_swallowed(self):
        u = self.add_user('susan')
        p = self.add_post()
        error = sa.exc.IntegrityError('INSERT', {}, Exception('boom'))
        with mock.patch.object(db.session, 'commit', side_effect=error):
            with self.assertRaises(sa.exc.IntegrityError):
                u.bookmark(p)
        self.assertEqual(self.bookmark_rows(), [])
        self.assertIs(u.bookmark(p), True)


class BookmarkMigrationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, 'migrate.db')
        self.config = type('MigrationConfig', (BookmarkTestConfig,), {
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + self.db_path})
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.app_context.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def inspector(self):
        return sa.inspect(db.engine)

    def test_there_is_a_single_head_and_it_descends_from_avatars(self):
        cfg = AlembicConfig(os.path.join(MIGRATIONS_DIR, 'alembic.ini'))
        cfg.set_main_option('script_location', MIGRATIONS_DIR)
        script = ScriptDirectory.from_config(cfg)
        self.assertEqual(len(script.get_heads()), 1)
        self.assertEqual(
            script.get_revision(BOOKMARKS_REVISION).down_revision,
            PARENT_REVISION)

    def test_upgrade_creates_the_table_and_downgrade_drops_it(self):
        upgrade(directory=MIGRATIONS_DIR, revision=BOOKMARKS_REVISION)
        inspector = self.inspector()
        self.assertIn('bookmark', inspector.get_table_names())
        columns = {c['name']: c for c in inspector.get_columns('bookmark')}
        self.assertEqual(set(columns),
                         {'id', 'user_id', 'post_id', 'timestamp'})
        for name, column in columns.items():
            self.assertFalse(column['nullable'], name)
        self.assertEqual(
            {i['name'] for i in inspector.get_indexes('bookmark')},
            {'ix_bookmark_user_id', 'ix_bookmark_post_id'})
        uniques = inspector.get_unique_constraints('bookmark')
        self.assertEqual([u['name'] for u in uniques],
                         ['uq_bookmark_user_post'])
        self.assertEqual(set(uniques[0]['column_names']),
                         {'user_id', 'post_id'})
        downgrade(directory=MIGRATIONS_DIR, revision=PARENT_REVISION)
        tables = self.inspector().get_table_names()
        self.assertNotIn('bookmark', tables)
        self.assertIn('post', tables)
        self.assertIn('user', tables)

    def test_deleting_a_post_removes_its_bookmarks_in_the_database(self):
        upgrade(directory=MIGRATIONS_DIR, revision=BOOKMARKS_REVISION)
        stamp = '2026-12-04 10:00:00.000000'
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute('PRAGMA foreign_keys=ON')
            user_id = conn.execute(
                'INSERT INTO "user" (username, email) '
                "VALUES ('john', 'john@example.com')").lastrowid
            kept = conn.execute(
                'INSERT INTO post (body, timestamp, user_id) VALUES (?, ?, ?)',
                ('kept', stamp, user_id)).lastrowid
            gone = conn.execute(
                'INSERT INTO post (body, timestamp, user_id) VALUES (?, ?, ?)',
                ('gone', stamp, user_id)).lastrowid
            for post_id in (kept, gone):
                conn.execute(
                    'INSERT INTO bookmark (user_id, post_id, timestamp) '
                    'VALUES (?, ?, ?)', (user_id, post_id, stamp))
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    'INSERT INTO bookmark (user_id, post_id, timestamp) '
                    'VALUES (?, ?, ?)', (user_id, 9999, stamp))
            conn.rollback()
            conn.execute('DELETE FROM post WHERE id = ?', (gone,))
            conn.commit()
            remaining = conn.execute(
                'SELECT post_id FROM bookmark').fetchall()
        finally:
            conn.close()
        self.assertEqual(remaining, [(kept,)])


if __name__ == '__main__':
    unittest.main(verbosity=2)

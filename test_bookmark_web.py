#!/usr/bin/env python
from datetime import datetime, timedelta
import re
from urllib.parse import parse_qs, urlsplit
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import Bookmark, Message, Post, User
from config import Config

T0 = datetime(2026, 12, 1, 9, 0, 0)
HOME_PATHS = ('/', '/index')
EMPTY_TEXT = 'You have not saved any posts yet.'
OFF_SITE_TARGETS = ['https://evil.example/x', '//evil.example/x',
                    '/\\evil.example', '\\\\evil.example',
                    'javascript:alert(1)', 'saved', ' //evil.example']


class BookmarkWebTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class BookmarkWebCsrfTestConfig(BookmarkWebTestConfig):
    WTF_CSRF_ENABLED = True


class BookmarkWebCase(unittest.TestCase):
    """Requests run in their own app contexts: Flask-Login keeps the current
    user on ``g``, so a context pushed for the whole test would leak one
    client's identity into the next request."""

    config_class = BookmarkWebTestConfig

    def setUp(self):
        self.app = create_app(self.config_class)
        self.ticks = 0
        with self.app.app_context():
            db.create_all()
            for username in ['author', 'john', 'susan']:
                self.add_user(username, password='cat')
        self.client = self.login('john')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    @staticmethod
    def add_user(username, password=None):
        u = User(username=username, email=username + '@example.com')
        if password:
            u.set_password(password)
        db.session.add(u)
        db.session.commit()
        return u

    @staticmethod
    def user_of(username):
        return db.session.scalar(
            sa.select(User).where(User.username == username))

    @staticmethod
    def csrf_token(client, path):
        body = client.get(path).get_data(as_text=True)
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         body).group(1)

    def login(self, username):
        client = self.app.test_client()
        data = {'username': username, 'password': 'cat'}
        if self.app.config['WTF_CSRF_ENABLED']:
            data['csrf_token'] = self.csrf_token(client, '/auth/login')
        response = client.post('/auth/login', data=data)
        self.assertEqual(response.status_code, 302)
        return client

    def add_posts(self, count=1, author='author'):
        """Posts get strictly increasing timestamps; returns their ids."""
        ids = []
        with self.app.app_context():
            user = self.user_of(author)
            for _ in range(count):
                self.ticks += 1
                post = Post(body='post {}'.format(self.ticks), author=user,
                            timestamp=T0 + timedelta(minutes=self.ticks))
                db.session.add(post)
                db.session.flush()
                ids.append(post.id)
            db.session.commit()
        return ids

    def add_bookmarks(self, post_ids, username='john'):
        """Writes the rows directly so each gets its own, later timestamp:
        the first id is the oldest save and the last the newest."""
        with self.app.app_context():
            user = self.user_of(username)
            for minutes, post_id in enumerate(post_ids):
                db.session.add(Bookmark(
                    user_id=user.id, post_id=post_id,
                    timestamp=T0 + timedelta(minutes=minutes)))
            db.session.commit()

    def saved_ids(self, username='john'):
        with self.app.app_context():
            query = sa.select(Bookmark.post_id).join(
                User, User.id == Bookmark.user_id).where(
                User.username == username).order_by(Bookmark.id)
            return list(db.session.scalars(query))

    def bookmark_count(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Bookmark))

    def follow(self, follower, followed):
        with self.app.app_context():
            self.user_of(follower).follow(self.user_of(followed))
            db.session.commit()

    def bookmark(self, post_id, client=None, **extra):
        return (client or self.client).post(
            '/posts/{}/bookmark'.format(post_id), data=extra)

    def unbookmark(self, post_id, client=None, **extra):
        return (client or self.client).post(
            '/posts/{}/unbookmark'.format(post_id), data=extra)

    def body(self, path, client=None):
        response = (client or self.client).get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    @staticmethod
    def button(body, post_id):
        match = re.search(
            r'<button\b[^>]*data-testid="bookmark-{}"[^>]*>(.*?)</button>'
            .format(post_id), body, re.S)
        return match.group(0) if match else None

    def label(self, body, post_id):
        button = self.button(body, post_id)
        self.assertIsNotNone(button, 'no toggle for post ' + str(post_id))
        return re.search(r'>(.*?)</button>', button, re.S).group(1).strip()

    @staticmethod
    def toggle_ids(body):
        return [int(i) for i in re.findall(r'data-testid="bookmark-(\d+)"',
                                           body)]

    @staticmethod
    def next_value(body):
        return re.search(r'<input type="hidden" name="next" value="([^"]*)">',
                         body).group(1)

    def assert_home(self, response, post_id):
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.netloc, '')
        self.assertIn(location.path, HOME_PATHS)
        self.assertEqual(location.fragment, 'post{}'.format(post_id))


class BookmarkAccessTests(BookmarkWebCase):
    def test_anonymous_requests_redirect_to_login(self):
        post_id = self.add_posts()[0]
        client = self.app.test_client()
        for method, path in [
                ('get', '/saved'),
                ('post', '/posts/{}/bookmark'.format(post_id)),
                ('post', '/posts/{}/unbookmark'.format(post_id))]:
            with self.subTest(path):
                response = getattr(client, method)(path)
                self.assertEqual(response.status_code, 302)
                location = urlsplit(response.headers['Location'])
                self.assertEqual(location.path, '/auth/login')
                self.assertEqual(parse_qs(location.query)['next'], [path])
        self.assertEqual(self.bookmark_count(), 0)

    def test_post_routes_reject_get(self):
        post_id = self.add_posts()[0]
        for action in ['bookmark', 'unbookmark']:
            with self.subTest(action):
                response = self.client.get(
                    '/posts/{}/{}'.format(post_id, action))
                self.assertEqual(response.status_code, 405)

    def test_unknown_post_is_404(self):
        self.assertEqual(self.bookmark(999).status_code, 404)
        self.assertEqual(self.unbookmark(999).status_code, 404)
        self.assertEqual(self.bookmark('abc').status_code, 404)
        self.assertEqual(self.bookmark_count(), 0)

    def test_saved_link_is_signed_in_only(self):
        anonymous = self.app.test_client().get('/auth/login')
        self.assertNotIn('/saved', anonymous.get_data(as_text=True))
        body = self.body('/index')
        self.assertIn('href="/saved"', body)
        self.assertNotIn('aria-current="page" href="/saved"', body)

    def test_saved_link_is_current_only_on_the_saved_page(self):
        body = self.body('/saved')
        self.assertIn('aria-current="page" href="/saved"', body)
        self.assertNotIn('aria-current="page" href="/events"', body)
        self.assertNotIn('aria-current="page" href="/my_rsvps"', body)
        self.assertNotIn('aria-current="page" href="/search"', body)
        self.assertNotIn('aria-current="page" href="/saved"',
                         self.body('/explore'))

    def test_saved_link_follows_my_rsvps(self):
        body = self.body('/index')
        self.assertLess(body.index('href="/my_rsvps"'),
                        body.index('href="/saved"'))

    def test_no_route_exposes_another_users_list(self):
        for path in ['/user/author/saved', '/user/john/saved',
                     '/user/author/bookmarks', '/user/john/bookmarks']:
            with self.subTest(path):
                self.assertEqual(self.client.get(path).status_code, 404)


class BookmarkActionTests(BookmarkWebCase):
    def test_bookmark_then_unbookmark(self):
        post_id = self.add_posts()[0]
        response = self.bookmark(post_id)
        self.assert_home(response, post_id)
        self.assertEqual(self.saved_ids(), [post_id])
        self.assert_home(self.unbookmark(post_id), post_id)
        self.assertEqual(self.saved_ids(), [])

    def test_bookmarking_twice_keeps_one_row(self):
        post_id = self.add_posts()[0]
        for _ in range(2):
            self.assertEqual(self.bookmark(post_id).status_code, 302)
        self.assertEqual(self.saved_ids(), [post_id])

    def test_unbookmarking_without_a_save_is_harmless(self):
        post_id = self.add_posts()[0]
        self.assert_home(self.unbookmark(post_id), post_id)
        self.assertEqual(self.bookmark_count(), 0)

    def test_each_user_keeps_their_own_list(self):
        first, second = self.add_posts(2)
        susan = self.login('susan')
        self.bookmark(first)
        self.bookmark(second, client=susan)
        self.assertEqual(self.saved_ids('john'), [first])
        self.assertEqual(self.saved_ids('susan'), [second])
        self.unbookmark(first, client=susan)
        self.assertEqual(self.saved_ids('john'), [first])
        self.assertEqual(self.saved_ids('susan'), [second])

    def test_own_post_can_be_saved(self):
        post_id = self.add_posts(author='john')[0]
        self.bookmark(post_id)
        self.assertEqual(self.saved_ids(), [post_id])

    def test_no_flash_message(self):
        post_id = self.add_posts()[0]
        self.bookmark(post_id)
        self.assertNotIn('alert-info', self.body('/explore'))
        self.unbookmark(post_id)
        self.assertNotIn('alert-info', self.body('/explore'))

    def test_local_next_is_honoured_with_the_post_anchor(self):
        post_id = self.add_posts()[0]
        response = self.bookmark(post_id, next='/explore?page=2')
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query, location.fragment),
                         ('/explore', 'page=2', 'post{}'.format(post_id)))
        self.assertEqual(location.netloc, '')

    def test_unbookmark_honours_next_too(self):
        post_id = self.add_posts()[0]
        self.bookmark(post_id)
        response = self.unbookmark(post_id, next='/saved?page=3')
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query, location.fragment),
                         ('/saved', 'page=3', 'post{}'.format(post_id)))

    def test_a_fragment_in_next_is_replaced(self):
        post_id = self.add_posts()[0]
        response = self.bookmark(post_id, next='/explore#other')
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.fragment),
                         ('/explore', 'post{}'.format(post_id)))

    def test_off_site_next_is_ignored(self):
        post_id = self.add_posts()[0]
        for target in OFF_SITE_TARGETS:
            with self.subTest(target):
                self.assert_home(self.bookmark(post_id, next=target),
                                 post_id)
                self.assert_home(self.unbookmark(post_id, next=target),
                                 post_id)

    def test_missing_next_goes_home(self):
        post_id = self.add_posts()[0]
        self.assert_home(self.bookmark(post_id), post_id)


class BookmarkCsrfTests(BookmarkWebCase):
    config_class = BookmarkWebCsrfTestConfig

    def test_post_without_token_changes_nothing(self):
        post_id = self.add_posts()[0]
        response = self.bookmark(post_id)
        self.assert_home(response, post_id)
        self.assertEqual(self.bookmark_count(), 0)

    def test_post_with_wrong_token_changes_nothing(self):
        post_id = self.add_posts()[0]
        response = self.bookmark(post_id, csrf_token='forged')
        self.assert_home(response, post_id)
        self.assertEqual(self.bookmark_count(), 0)

    def test_unbookmark_without_token_keeps_the_save(self):
        post_id = self.add_posts()[0]
        self.add_bookmarks([post_id])
        self.unbookmark(post_id)
        self.unbookmark(post_id, csrf_token='forged')
        self.assertEqual(self.saved_ids(), [post_id])

    def test_failed_check_still_honours_a_local_next(self):
        post_id = self.add_posts()[0]
        response = self.bookmark(post_id, next='/explore')
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.fragment),
                         ('/explore', 'post{}'.format(post_id)))
        self.assertEqual(self.bookmark_count(), 0)

    def test_post_with_page_token_works(self):
        post_id = self.add_posts()[0]
        token = self.csrf_token(self.client, '/explore')
        response = self.bookmark(post_id, csrf_token=token)
        self.assert_home(response, post_id)
        self.assertEqual(self.saved_ids(), [post_id])
        token = self.csrf_token(self.client, '/explore')
        self.unbookmark(post_id, csrf_token=token)
        self.assertEqual(self.saved_ids(), [])

    def test_every_toggle_carries_a_token(self):
        post_id = self.add_posts()[0]
        self.follow('john', 'author')
        for saved in (False, True):
            if saved:
                self.add_bookmarks([post_id])
            for path in ['/index', '/explore', '/user/author',
                         '/search?q=post', '/saved']:
                if path == '/saved' and not saved:
                    continue
                with self.subTest(path=path, saved=saved):
                    forms = re.findall(
                        r'<form action="/posts/\d+/(?:un)?bookmark".*?</form>',
                        self.body(path), re.S)
                    self.assertEqual(len(forms), 1)
                    self.assertIn('name="csrf_token"', forms[0])


class BookmarkToggleTests(BookmarkWebCase):
    PATHS = ['/index', '/explore', '/user/author', '/search?q=post']

    def setUp(self):
        super().setUp()
        self.post_ids = self.add_posts(3)
        self.follow('john', 'author')

    def newest_first(self):
        return list(reversed(self.post_ids))

    def test_save_under_every_post_on_each_page(self):
        for path in self.PATHS:
            with self.subTest(path):
                body = self.body(path)
                self.assertEqual(self.toggle_ids(body), self.newest_first())
                for post_id in self.post_ids:
                    self.assertEqual(self.label(body, post_id), 'Save')

    def test_save_markup(self):
        post_id = self.post_ids[1]
        body = self.body('/explore')
        button = self.button(body, post_id)
        self.assertIn('type="submit"', button)
        self.assertIn('class="btn btn-sm btn-outline-primary"', button)
        self.assertIn('aria-pressed="false"', button)
        self.assertIn('aria-describedby="post{}"'.format(post_id), button)
        self.assertIn('<span id="post{}">'.format(post_id), body)
        self.assertIn(
            '<form action="/posts/{}/bookmark" method="post"'.format(post_id),
            body)

    def test_saved_markup(self):
        post_id = self.post_ids[1]
        self.bookmark(post_id)
        body = self.body('/explore')
        button = self.button(body, post_id)
        self.assertIn('type="submit"', button)
        self.assertIn('class="btn btn-sm btn-primary"', button)
        self.assertIn('aria-pressed="true"', button)
        self.assertIn('aria-describedby="post{}"'.format(post_id), button)
        self.assertEqual(self.label(body, post_id), 'Saved')
        self.assertIn(
            '<form action="/posts/{}/unbookmark" method="post"'.format(
                post_id), body)

    def test_hidden_next_is_the_current_page(self):
        for path in ['/explore', '/explore?page=1', '/user/author',
                     '/search?q=post']:
            with self.subTest(path):
                self.assertEqual(self.next_value(self.body(path)), path)

    def test_state_flips_on_every_page(self):
        saved = self.post_ids[1]
        self.bookmark(saved)
        for path in self.PATHS:
            with self.subTest(path, state='saved'):
                body = self.body(path)
                for post_id in self.post_ids:
                    expected = 'Saved' if post_id == saved else 'Save'
                    self.assertEqual(self.label(body, post_id), expected)
        self.unbookmark(saved)
        for path in self.PATHS:
            with self.subTest(path, state='restored'):
                body = self.body(path)
                for post_id in self.post_ids:
                    self.assertEqual(self.label(body, post_id), 'Save')

    def test_other_users_saves_do_not_show(self):
        susan = self.login('susan')
        self.bookmark(self.post_ids[0], client=susan)
        for path in self.PATHS:
            with self.subTest(path):
                body = self.body(path)
                for post_id in self.post_ids:
                    self.assertEqual(self.label(body, post_id), 'Save')

    def test_second_page_of_explore_has_its_own_state(self):
        extra = self.add_posts(25)
        oldest = self.post_ids[0]
        self.bookmark(oldest)
        self.assertEqual(self.toggle_ids(self.body('/explore')),
                         list(reversed(self.post_ids + extra))[:25])
        body = self.body('/explore?page=2')
        self.assertEqual(self.toggle_ids(body), self.newest_first())
        self.assertEqual(self.label(body, oldest), 'Saved')
        self.assertEqual(self.label(body, self.post_ids[1]), 'Save')

    def test_messages_page_is_unchanged(self):
        with self.app.app_context():
            message = Message(author=self.user_of('susan'),
                              recipient=self.user_of('john'),
                              body='hi there')
            db.session.add(message)
            db.session.commit()
            message_id = message.id
        body = self.body('/messages')
        self.assertIn('<span id="post{}">hi there</span>\n{}\n{}</td>'.format(
            message_id, ' ' * 16, ' ' * 12), body)
        self.assertNotIn('bookmark', body)
        self.assertNotIn('aria-pressed', body)
        self.assertNotIn('data-testid', body)


class SavedPageTests(BookmarkWebCase):
    def test_empty_state(self):
        self.add_posts(2)
        body = self.body('/saved')
        self.assertIn('<title>Saved - Microblog</title>', body)
        self.assertIn('<h1>Saved</h1>', body)
        self.assertIn('data-testid="saved-empty"', body)
        self.assertIn('>{}</p>'.format(EMPTY_TEXT), body)
        self.assertEqual(self.toggle_ids(body), [])
        self.assertNotIn('<span id="post', body)

    def test_empty_state_disappears_with_a_save(self):
        post_id = self.add_posts()[0]
        self.bookmark(post_id)
        body = self.body('/saved')
        self.assertNotIn('saved-empty', body)
        self.assertNotIn(EMPTY_TEXT, body)
        self.assertEqual(self.toggle_ids(body), [post_id])

    def test_lists_only_my_posts_newest_saved_first(self):
        first, second, third, other = self.add_posts(4)
        self.add_bookmarks([first, third, second])
        self.add_bookmarks([other], username='susan')
        body = self.body('/saved')
        self.assertEqual(self.toggle_ids(body), [second, third, first])
        for post_id in (first, second, third):
            self.assertEqual(self.label(body, post_id), 'Saved')
        self.assertEqual(self.toggle_ids(self.body(
            '/saved', client=self.login('susan'))), [other])

    def test_order_follows_the_save_not_the_post(self):
        older, newer = self.add_posts(2)
        self.bookmark(newer)
        self.bookmark(older)
        self.assertEqual(self.toggle_ids(self.body('/saved')),
                         [older, newer])

    def test_query_parameters_cannot_pick_another_list(self):
        mine, theirs = self.add_posts(2)
        self.add_bookmarks([mine])
        self.add_bookmarks([theirs], username='susan')
        with self.app.app_context():
            susan_id = self.user_of('susan').id
        for query in ['user={}'.format(susan_id), 'user=susan',
                      'username=susan', 'user_id={}'.format(susan_id)]:
            with self.subTest(query):
                self.assertEqual(
                    self.toggle_ids(self.body('/saved?' + query)), [mine])

    def test_paging_is_25_per_page(self):
        ids = self.add_posts(26)
        self.add_bookmarks(ids)
        newest_first = list(reversed(ids))
        first = self.body('/saved')
        self.assertEqual(self.toggle_ids(first), newest_first[:25])
        self.assertIn('href="/saved?page=2"', first)
        self.assertEqual(self.toggle_ids(first), self.toggle_ids(
            self.body('/saved?page=1')))
        second = self.body('/saved?page=2')
        self.assertEqual(self.toggle_ids(second), newest_first[25:])
        self.assertIn('href="/saved?page=1"', second)
        self.assertNotIn('saved-empty', second)

    def test_bad_page_numbers_do_not_break_the_page(self):
        ids = self.add_posts(3)
        self.add_bookmarks(ids)
        for query in ['page=abc', 'page=0', 'page=-4', 'page=']:
            with self.subTest(query):
                self.assertEqual(
                    self.toggle_ids(self.body('/saved?' + query)),
                    list(reversed(ids)))

    def test_page_past_the_end_redirects_to_the_last_page(self):
        ids = self.add_posts(26)
        self.add_bookmarks(ids)
        response = self.client.get('/saved?page=9')
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query),
                         ('/saved', 'page=2'))

    def test_page_past_the_end_of_an_empty_list_shows_the_empty_state(self):
        response = self.client.get('/saved?page=3')
        self.assertEqual(response.status_code, 200)
        self.assertIn(EMPTY_TEXT, response.get_data(as_text=True))

    def test_unsaving_from_the_page_removes_the_post(self):
        keep, drop = self.add_posts(2)
        self.add_bookmarks([keep, drop])
        body = self.body('/saved')
        self.assertEqual(self.label(body, drop), 'Saved')
        response = self.unbookmark(drop, next=self.next_value(body))
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.path, '/saved')
        self.assertEqual(self.saved_ids(), [keep])
        self.assertEqual(self.toggle_ids(self.body('/saved')), [keep])

    def test_removing_the_only_post_on_page_two_lands_on_page_one(self):
        ids = self.add_posts(26)
        self.add_bookmarks(ids)
        page_two = self.body('/saved?page=2')
        self.assertEqual(self.toggle_ids(page_two), [ids[0]])
        response = self.unbookmark(ids[0], next=self.next_value(page_two))
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query),
                         ('/saved', 'page=2'))
        response = self.client.get('/saved?page=2')
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query),
                         ('/saved', 'page=1'))
        body = self.body('/saved?page=1')
        self.assertEqual(self.toggle_ids(body), list(reversed(ids[1:])))
        self.assertNotIn('href="/saved?page=2"', body)

    def test_saved_posts_of_others_are_listed_with_their_author(self):
        post_id = self.add_posts(author='susan')[0]
        self.bookmark(post_id)
        body = self.body('/saved')
        self.assertIn('href="/user/susan"', body)
        self.assertIn('post 1', body)


class BookmarkQueryCountTests(BookmarkWebCase):
    PATHS = ['/index', '/explore', '/user/author', '/search?q=post', '/saved']

    def statements(self, path):
        with self.app.app_context():
            engine = db.engine
        recorded = []

        def record(conn, cursor, statement, *args):
            recorded.append(statement)

        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            self.body(path)
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        return recorded

    def test_query_count_does_not_grow_with_the_posts(self):
        self.follow('john', 'author')
        few = self.add_posts(3)
        self.add_bookmarks(few[:1])
        before = {path: self.statements(path) for path in self.PATHS}
        more = self.add_posts(22)
        self.add_bookmarks(more[::2])
        for path in self.PATHS:
            with self.subTest(path):
                after = self.statements(path)
                self.assertEqual(len(after), len(before[path]))

    def test_one_bookmark_lookup_per_page(self):
        self.follow('john', 'author')
        ids = self.add_posts(25)
        self.add_bookmarks(ids[::2])
        for path in ['/index', '/explore', '/user/author', '/search?q=post']:
            with self.subTest(path):
                lookups = [s for s in self.statements(path)
                           if 'FROM bookmark' in s]
                self.assertEqual(len(lookups), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)

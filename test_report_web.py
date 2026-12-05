#!/usr/bin/env python
from datetime import datetime, timedelta
import html
import re
from urllib.parse import parse_qs, urlsplit
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import Bookmark, Message, Post, Report, User
from config import Config

T0 = datetime(2026, 12, 1, 9, 0, 0)
HOME_PATHS = ('/', '/index')
THANKS = 'Thanks, a moderator will review this post.'
ALREADY_REPORTED = 'You have already reported this post.'
ALREADY_RESOLVED = 'This report has already been resolved.'
HIDDEN_MARKER = 'Hidden by a moderator'
EMPTY_QUEUE = 'No open reports.'
OFF_SITE_TARGETS = ['https://evil.example/x', '//evil.example/x',
                    '/\\evil.example', '\\\\evil.example',
                    'javascript:alert(1)', 'explore', ' //evil.example']


class ReportWebTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ReportWebCsrfTestConfig(ReportWebTestConfig):
    WTF_CSRF_ENABLED = True


class ReportWebCase(unittest.TestCase):
    """Requests run in their own app contexts: Flask-Login keeps the current
    user on ``g``, so a context pushed for the whole test would leak one
    client's identity into the next request."""

    config_class = ReportWebTestConfig
    FEEDS = ['/index', '/explore', '/user/author', '/search?q=post']

    def setUp(self):
        self.app = create_app(self.config_class)
        self.ticks = 0
        with self.app.app_context():
            db.create_all()
            for username in ['author', 'john', 'susan', 'mod']:
                self.add_user(username, password='cat')
            self.user_of('mod').is_moderator = True
            db.session.commit()
        self.client = self.login('john')
        self.mod = self.login('mod')
        self.author = self.login('author')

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

    def add_report(self, post_id, reporter='john', reason='spam', note=None,
                   minutes=0):
        with self.app.app_context():
            report = Report(post_id=post_id, reason=reason, note=note,
                            reporter_id=self.user_of(reporter).id,
                            timestamp=T0 + timedelta(minutes=minutes))
            db.session.add(report)
            db.session.commit()
            return report.id

    def add_bookmark(self, post_id, username='john'):
        with self.app.app_context():
            db.session.add(Bookmark(user_id=self.user_of(username).id,
                                    post_id=post_id, timestamp=T0))
            db.session.commit()

    def follow(self, follower, followed):
        with self.app.app_context():
            self.user_of(follower).follow(self.user_of(followed))
            db.session.commit()

    def hide_post(self, post_id):
        with self.app.app_context():
            db.session.get(Post, post_id).hidden = True
            db.session.commit()

    def is_hidden(self, post_id):
        with self.app.app_context():
            return db.session.get(Post, post_id).hidden

    def report_rows(self):
        with self.app.app_context():
            query = sa.select(Report).order_by(Report.id)
            return [(r.post_id, r.reporter.username, r.reason, r.note,
                     r.status) for r in db.session.scalars(query)]

    def statuses(self):
        return [row[4] for row in self.report_rows()]

    def report(self, post_id, client=None, **data):
        return (client or self.client).post(
            '/posts/{}/report'.format(post_id), data=data)

    def hide(self, report_id, client=None, **data):
        return (client or self.mod).post(
            '/reports/{}/hide'.format(report_id), data=data)

    def dismiss(self, report_id, client=None, **data):
        return (client or self.mod).post(
            '/reports/{}/dismiss'.format(report_id), data=data)

    def body(self, path, client=None):
        response = (client or self.client).get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    @staticmethod
    def link_ids(body):
        return [int(i) for i in re.findall(r'data-testid="report-(\d+)"',
                                           body)]

    @staticmethod
    def link(body, post_id):
        match = re.search(
            r'<a\b[^>]*data-testid="report-{}"[^>]*>(.*?)</a>'.format(post_id),
            body, re.S)
        return match.group(0) if match else None

    @staticmethod
    def queue_ids(body, action):
        return [int(i) for i in re.findall(
            r'data-testid="report-{}-(\d+)"'.format(action), body)]

    @staticmethod
    def next_value(body):
        match = re.search(r'<input type="hidden" name="next" value="([^"]*)">',
                          body)
        return html.unescape(match.group(1)) if match else None

    def assert_redirect(self, response, path, fragment=''):
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.netloc, '')
        self.assertEqual(location.path, path)
        self.assertEqual(location.fragment, fragment)

    def assert_home(self, response, post_id):
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.netloc, '')
        self.assertIn(location.path, HOME_PATHS)
        self.assertEqual(location.fragment, 'post{}'.format(post_id))


class ReportLinkTests(ReportWebCase):
    def setUp(self):
        super().setUp()
        self.post_ids = self.add_posts(3)
        self.mine = self.add_posts(1, 'john')[0]
        self.follow('john', 'author')

    def newest_first(self):
        return list(reversed(self.post_ids))

    def test_link_under_other_users_posts_on_every_feed(self):
        for path in self.FEEDS:
            with self.subTest(path):
                self.assertEqual(self.link_ids(self.body(path)),
                                 self.newest_first())

    def test_link_on_the_saved_page(self):
        self.add_bookmark(self.post_ids[1])
        self.assertEqual(self.link_ids(self.body('/saved')),
                         [self.post_ids[1]])

    def test_never_under_the_viewers_own_posts(self):
        for path in self.FEEDS + ['/user/john']:
            with self.subTest(path):
                body = self.body(path)
                self.assertNotIn(self.mine, self.link_ids(body))
                self.assertIsNone(self.link(body, self.mine))
        own_page = self.body('/user/john')
        self.assertIn('<span id="post{}">'.format(self.mine), own_page)
        self.assertEqual(self.link_ids(own_page), [])

    def test_author_gets_a_link_only_under_other_users_posts(self):
        body = self.body('/explore', self.author)
        self.assertEqual(self.link_ids(body), [self.mine])

    def test_link_markup(self):
        post_id = self.post_ids[1]
        link = self.link(self.body('/explore'), post_id)
        self.assertTrue(link.startswith('<a '))
        self.assertIn('href="/posts/{}/report?next='.format(post_id), link)
        self.assertEqual(re.search(r'>(.*?)</a>', link, re.S).group(1).strip(),
                         'Report')

    def test_next_is_the_current_page(self):
        post_id = self.post_ids[0]
        for path in ['/explore', '/user/author', '/search?q=post']:
            with self.subTest(path):
                link = self.link(self.body(path), post_id)
                href = html.unescape(re.search(r'href="([^"]*)"', link)
                                     .group(1))
                self.assertEqual(
                    parse_qs(urlsplit(href).query)['next'], [path])

    def test_next_keeps_the_page_number(self):
        self.add_posts(30)
        body = self.body('/explore?page=2')
        post_id = self.link_ids(body)[0]
        href = html.unescape(
            re.search(r'href="([^"]*)"', self.link(body, post_id)).group(1))
        self.assertEqual(parse_qs(urlsplit(href).query)['next'],
                         ['/explore?page=2'])

    def test_no_link_on_the_messages_page(self):
        with self.app.app_context():
            db.session.add(Message(author=self.user_of('author'),
                                   recipient=self.user_of('john'),
                                   body='hello john'))
            db.session.commit()
        body = self.body('/messages')
        self.assertIn('hello john', body)
        self.assertNotIn('data-testid="report-', body)
        self.assertNotIn('/report', body)
        self.assertNotIn(HIDDEN_MARKER, body)

    def test_bookmark_toggle_still_renders_beside_the_link(self):
        post_id = self.post_ids[0]
        body = self.body('/explore')
        bookmark = 'data-testid="bookmark-{}"'.format(post_id)
        report = 'data-testid="report-{}"'.format(post_id)
        self.assertIn(bookmark, body)
        self.assertIn(report, body)
        self.assertLess(body.index(bookmark), body.index(report))

    def test_no_marker_when_nothing_is_hidden(self):
        for path in self.FEEDS:
            with self.subTest(path):
                self.assertNotIn(HIDDEN_MARKER, self.body(path))


class ReportPageTests(ReportWebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.add_posts()[0]

    def path(self, post_id=None):
        return '/posts/{}/report'.format(post_id or self.post_id)

    def test_page_has_the_form(self):
        body = self.body(self.path())
        self.assertIn('post 1', body)
        self.assertIn('<form action="{}" method="post"'.format(self.path()),
                      body)
        for value, label in [('spam', 'Spam'), ('harassment', 'Harassment'),
                             ('other', 'Other')]:
            self.assertIn('<option value="{}">{}</option>'.format(
                value, label), body)
        self.assertIn('<textarea', body)
        self.assertIn('name="note"', body)
        self.assertIn('type="submit"', body)

    def test_page_carries_a_local_next(self):
        for target in ['/explore', '/explore?page=2', '/user/author']:
            with self.subTest(target):
                body = self.body(self.path() + '?next=' + target)
                self.assertEqual(self.next_value(body), target)

    def test_page_drops_a_missing_or_off_site_next(self):
        self.assertIsNone(self.next_value(self.body(self.path())))
        for target in OFF_SITE_TARGETS:
            with self.subTest(target):
                response = self.client.get(self.path(),
                                           query_string={'next': target})
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(
                    self.next_value(response.get_data(as_text=True)))

    def test_report_with_reason_and_note(self):
        response = self.client.post(
            self.path(), data={'reason': 'harassment', 'note': 'rude'},
            follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(THANKS, response.get_data(as_text=True))
        self.assertEqual(self.report_rows(),
                         [(self.post_id, 'john', 'harassment', 'rude',
                           'open')])

    def test_every_reason_is_accepted(self):
        for reason in ['spam', 'harassment', 'other']:
            post_id = self.add_posts()[0]
            with self.subTest(reason):
                response = self.report(post_id, reason=reason)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.report_rows()[-1][:3],
                                 (post_id, 'john', reason))

    def test_note_is_optional_and_an_empty_note_is_stored_as_null(self):
        self.report(self.post_id, reason='other', note='   ')
        self.assertEqual(self.report_rows()[0][3], None)

    def test_success_goes_back_to_the_page_it_came_from(self):
        response = self.report(self.post_id, reason='spam',
                               next='/explore?page=2')
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query, location.fragment),
                         ('/explore', 'page=2', 'post{}'.format(self.post_id)))

    def test_success_without_next_goes_home(self):
        self.assert_home(self.report(self.post_id, reason='spam'),
                         self.post_id)

    def test_off_site_next_goes_home(self):
        for target in OFF_SITE_TARGETS:
            post_id = self.add_posts()[0]
            with self.subTest(target):
                response = self.report(post_id, reason='spam', next=target)
                self.assert_home(response, post_id)

    def test_repeat_flashes_already_reported_and_keeps_one_row(self):
        self.report(self.post_id, reason='spam', note='first')
        response = self.client.post(
            self.path(), data={'reason': 'other', 'note': 'second',
                               'next': '/explore'}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(ALREADY_REPORTED, body)
        self.assertNotIn(THANKS, body)
        self.assertEqual(self.report_rows(),
                         [(self.post_id, 'john', 'spam', 'first', 'open')])

    def test_repeat_redirects_like_a_first_report(self):
        self.report(self.post_id, reason='spam')
        response = self.report(self.post_id, reason='spam',
                               next='/user/author')
        self.assert_redirect(response, '/user/author',
                             'post{}'.format(self.post_id))

    def test_a_repeat_is_refused_after_the_report_was_dismissed(self):
        report_id = self.add_report(self.post_id)
        self.dismiss(report_id)
        response = self.client.post(
            self.path(), data={'reason': 'spam'}, follow_redirects=True)
        self.assertIn(ALREADY_REPORTED, response.get_data(as_text=True))
        self.assertEqual(len(self.report_rows()), 1)

    def test_two_users_can_report_the_same_post(self):
        susan = self.login('susan')
        self.report(self.post_id, reason='spam')
        self.report(self.post_id, client=susan, reason='other')
        self.assertEqual([row[1] for row in self.report_rows()],
                         ['john', 'susan'])

    def test_a_300_character_note_is_accepted(self):
        response = self.report(self.post_id, reason='spam', note='n' * 300)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.report_rows()[0][3]), 300)

    def test_a_301_character_note_shows_an_error_and_creates_nothing(self):
        response = self.report(self.post_id, reason='spam', note='n' * 301,
                               next='/explore')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Note must be at most 300 characters.', body)
        self.assertIn('is-invalid', body)
        self.assertEqual(self.report_rows(), [])
        self.assertEqual(self.next_value(body), '/explore')

    def test_a_bad_reason_shows_an_error_and_creates_nothing(self):
        for reason in ['', 'bogus', 'SPAM']:
            with self.subTest(reason):
                response = self.report(self.post_id, reason=reason)
                self.assertEqual(response.status_code, 200)
                self.assertIn('invalid-feedback',
                              response.get_data(as_text=True))
        self.assertEqual(self.report_rows(), [])

    def test_a_missing_reason_creates_nothing(self):
        self.assertEqual(self.report(self.post_id, note='x').status_code, 200)
        self.assertEqual(self.report_rows(), [])


class ReportRefusalTests(ReportWebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.add_posts()[0]
        self.mine = self.add_posts(1, 'john')[0]

    def test_own_post_is_403_on_get_and_post(self):
        path = '/posts/{}/report'.format(self.mine)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.report(self.mine, reason='spam').status_code,
                         403)
        self.assertEqual(self.report_rows(), [])

    def test_own_hidden_post_is_still_403(self):
        self.hide_post(self.mine)
        path = '/posts/{}/report'.format(self.mine)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.report(self.mine, reason='spam').status_code,
                         403)

    def test_hidden_post_is_404_for_everyone_else(self):
        self.hide_post(self.post_id)
        path = '/posts/{}/report'.format(self.post_id)
        for name, client in [('john', self.client), ('mod', self.mod)]:
            with self.subTest(name):
                self.assertEqual(client.get(path).status_code, 404)
                self.assertEqual(
                    self.report(self.post_id, client=client,
                                reason='spam').status_code, 404)
        self.assertEqual(self.report_rows(), [])

    def test_hidden_post_is_404_even_after_it_was_reported(self):
        self.report(self.post_id, reason='spam')
        self.hide_post(self.post_id)
        response = self.report(self.post_id, reason='spam')
        self.assertEqual(response.status_code, 404)

    def test_unknown_post_is_404(self):
        self.assertEqual(self.client.get('/posts/999/report').status_code,
                         404)
        self.assertEqual(self.report(999, reason='spam').status_code, 404)
        self.assertEqual(self.client.get('/posts/abc/report').status_code,
                         404)

    def test_anonymous_requests_redirect_to_login(self):
        client = self.app.test_client()
        path = '/posts/{}/report'.format(self.post_id)
        for method in ['get', 'post']:
            with self.subTest(method):
                response = getattr(client, method)(path)
                self.assertEqual(response.status_code, 302)
                location = urlsplit(response.headers['Location'])
                self.assertEqual(location.path, '/auth/login')
                self.assertEqual(parse_qs(location.query)['next'], [path])
        self.assertEqual(self.report_rows(), [])


class ReportCsrfTests(ReportWebCase):
    config_class = ReportWebCsrfTestConfig

    def setUp(self):
        super().setUp()
        self.post_id = self.add_posts()[0]
        self.path = '/posts/{}/report'.format(self.post_id)

    def test_post_without_token_creates_nothing(self):
        response = self.report(self.post_id, reason='spam')
        self.assertEqual(response.status_code, 200)
        self.assertIn('CSRF', response.get_data(as_text=True))
        self.assertEqual(self.report_rows(), [])

    def test_post_with_wrong_token_creates_nothing(self):
        self.client.get(self.path)
        response = self.report(self.post_id, reason='spam',
                               csrf_token='forged')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.report_rows(), [])

    def test_post_with_page_token_works(self):
        token = self.csrf_token(self.client, self.path)
        response = self.report(self.post_id, reason='spam', csrf_token=token)
        self.assert_home(response, self.post_id)
        self.assertEqual(len(self.report_rows()), 1)

    def test_report_form_carries_a_token(self):
        self.assertIn('name="csrf_token"', self.body(self.path))

    def test_moderator_posts_need_a_token(self):
        report_id = self.add_report(self.post_id)
        for action in (self.hide, self.dismiss):
            with self.subTest(action.__name__):
                response = action(report_id, csrf_token='forged')
                self.assert_redirect(response, '/reports')
                self.assertEqual(self.statuses(), ['open'])
                self.assertFalse(self.is_hidden(self.post_id))

    def test_moderator_posts_with_a_page_token_work(self):
        report_id = self.add_report(self.post_id)
        token = self.csrf_token(self.mod, '/reports')
        response = self.hide(report_id, csrf_token=token)
        self.assert_redirect(response, '/reports')
        self.assertEqual(self.statuses(), ['hidden'])
        self.assertTrue(self.is_hidden(self.post_id))

    def test_non_moderators_get_403_even_with_a_bad_token(self):
        report_id = self.add_report(self.post_id)
        for action in (self.hide, self.dismiss):
            with self.subTest(action.__name__):
                response = action(report_id, client=self.client,
                                  csrf_token='forged')
                self.assertEqual(response.status_code, 403)
                response = action(report_id, client=self.client)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.statuses(), ['open'])

    def test_every_queue_button_sits_in_a_form_with_a_token(self):
        report_id = self.add_report(self.post_id)
        body = self.body('/reports', self.mod)
        for action in ['hide', 'dismiss']:
            with self.subTest(action):
                forms = re.findall(
                    r'<form action="/reports/{}/{}".*?</form>'.format(
                        report_id, action), body, re.S)
                self.assertEqual(len(forms), 1)
                self.assertIn('name="csrf_token"', forms[0])


class ReportQueueTests(ReportWebCase):
    def test_non_moderator_gets_403(self):
        self.assertEqual(self.client.get('/reports').status_code, 403)
        self.assertEqual(self.author.get('/reports').status_code, 403)

    def test_non_moderator_gets_403_on_both_posts(self):
        post_id = self.add_posts()[0]
        report_id = self.add_report(post_id)
        for action in (self.hide, self.dismiss):
            with self.subTest(action.__name__):
                self.assertEqual(
                    action(report_id, client=self.client).status_code, 403)
                self.assertEqual(
                    action(999, client=self.client).status_code, 403)
        self.assertEqual(self.statuses(), ['open'])
        self.assertFalse(self.is_hidden(post_id))

    def test_anonymous_requests_redirect_to_login(self):
        client = self.app.test_client()
        for method, path in [('get', '/reports'),
                             ('post', '/reports/1/hide'),
                             ('post', '/reports/1/dismiss')]:
            with self.subTest(path):
                response = getattr(client, method)(path)
                self.assertEqual(response.status_code, 302)
                location = urlsplit(response.headers['Location'])
                self.assertEqual(location.path, '/auth/login')
                self.assertEqual(parse_qs(location.query)['next'], [path])

    def test_post_routes_reject_get(self):
        for action in ['hide', 'dismiss']:
            with self.subTest(action):
                response = self.mod.get('/reports/1/{}'.format(action))
                self.assertEqual(response.status_code, 405)

    def test_empty_state(self):
        body = self.body('/reports', self.mod)
        self.assertIn(EMPTY_QUEUE, body)
        self.assertEqual(self.queue_ids(body, 'hide'), [])

    def test_oldest_report_comes_first(self):
        first, second, third = self.add_posts(3)
        latest = self.add_report(first, minutes=30)
        oldest = self.add_report(second, minutes=10)
        middle = self.add_report(third, minutes=20)
        body = self.body('/reports', self.mod)
        self.assertEqual(self.queue_ids(body, 'hide'),
                         [oldest, middle, latest])
        self.assertEqual(self.queue_ids(body, 'dismiss'),
                         [oldest, middle, latest])
        self.assertNotIn(EMPTY_QUEUE, body)

    def test_row_shows_every_field_and_both_buttons(self):
        post_id = self.add_posts()[0]
        report_id = self.add_report(post_id, reporter='susan',
                                    reason='harassment', note='sent me spam',
                                    minutes=5)
        body = self.body('/reports', self.mod)
        row = re.search(
            r'<li [^>]*data-testid="report-row-{}".*?</li>'.format(report_id),
            body, re.S).group(0)
        self.assertIn('post 1', row)
        self.assertIn('href="/user/author"', row)
        self.assertIn('href="/user/susan"', row)
        self.assertIn('Harassment', row)
        self.assertIn('sent me spam', row)
        self.assertIn('flask-moment', row)
        hide = re.search(
            r'<button\b[^>]*data-testid="report-hide-{}"[^>]*>(.*?)</button>'
            .format(report_id), row, re.S)
        dismiss = re.search(
            r'<button\b[^>]*data-testid="report-dismiss-{}"[^>]*>(.*?)'
            r'</button>'.format(report_id), row, re.S)
        self.assertEqual(hide.group(1).strip(), 'Hide post')
        self.assertEqual(dismiss.group(1).strip(), 'Dismiss')

    def test_a_report_without_a_note_shows_no_note_line(self):
        post_id = self.add_posts()[0]
        self.add_report(post_id, note=None)
        self.assertNotIn('Note:', self.body('/reports', self.mod))

    def test_post_text_is_escaped(self):
        with self.app.app_context():
            post = Post(body='<b>bold</b>', author=self.user_of('author'),
                        timestamp=T0)
            db.session.add(post)
            db.session.commit()
            post_id = post.id
        self.add_report(post_id, note='<i>x</i>')
        body = self.body('/reports', self.mod)
        self.assertIn('&lt;b&gt;bold&lt;/b&gt;', body)
        self.assertIn('&lt;i&gt;x&lt;/i&gt;', body)

    def test_resolved_reports_leave_the_queue(self):
        first, second, third = self.add_posts(3)
        hidden = self.add_report(first, minutes=1)
        dismissed = self.add_report(second, minutes=2)
        still_open = self.add_report(third, minutes=3)
        self.hide(hidden)
        self.dismiss(dismissed)
        body = self.body('/reports', self.mod)
        self.assertEqual(self.queue_ids(body, 'hide'), [still_open])

    def test_queue_is_paginated(self):
        post_ids = self.add_posts(26)
        report_ids = [self.add_report(post_id, minutes=i)
                      for i, post_id in enumerate(post_ids)]
        page_one = self.body('/reports', self.mod)
        self.assertEqual(self.queue_ids(page_one, 'hide'), report_ids[:25])
        self.assertIn('href="/reports?page=2"', page_one)
        page_two = self.body('/reports?page=2', self.mod)
        self.assertEqual(self.queue_ids(page_two, 'hide'), report_ids[25:])
        self.assertIn('href="/reports?page=1"', page_two)
        beyond = self.body('/reports?page=3', self.mod)
        self.assertEqual(self.queue_ids(beyond, 'hide'), [])

    def test_reports_link_is_moderator_only(self):
        self.assertIn('href="/reports"', self.body('/index', self.mod))
        self.assertNotIn('href="/reports"', self.body('/index'))
        anonymous = self.app.test_client().get('/auth/login')
        self.assertNotIn('/reports', anonymous.get_data(as_text=True))

    def test_reports_link_is_current_only_on_the_queue(self):
        body = self.body('/reports', self.mod)
        self.assertIn('aria-current="page" href="/reports"', body)
        self.assertNotIn('aria-current="page" href="/saved"', body)
        self.assertNotIn('aria-current="page" href="/reports"',
                         self.body('/explore', self.mod))

    def test_reports_link_follows_search(self):
        body = self.body('/index', self.mod)
        self.assertLess(body.index('href="/search"'),
                        body.index('href="/reports"'))


class ReportResolveTests(ReportWebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.add_posts()[0]
        self.other_id = self.add_posts()[0]
        self.follow('john', 'author')
        self.add_bookmark(self.post_id)
        self.report_id = self.add_report(self.post_id, reporter='susan')

    def test_hide_resolves_the_report_and_flashes(self):
        response = self.mod.post('/reports/{}/hide'.format(self.report_id),
                                 follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('The post has been hidden.', body)
        self.assertEqual(self.queue_ids(body, 'hide'), [])
        self.assertEqual(self.statuses(), ['hidden'])
        self.assertTrue(self.is_hidden(self.post_id))
        self.assertFalse(self.is_hidden(self.other_id))

    def test_hide_redirects_to_the_queue(self):
        self.assert_redirect(self.hide(self.report_id), '/reports')

    def test_hidden_post_is_gone_for_other_users_on_every_page(self):
        self.hide(self.report_id)
        for name, client in [('john', self.client), ('susan', self.login(
                'susan')), ('mod', self.mod)]:
            for path in self.FEEDS + ['/saved']:
                with self.subTest(name=name, path=path):
                    body = self.body(path, client)
                    self.assertNotIn('data-testid="report-{}"'.format(
                        self.post_id), body)
                    self.assertNotIn(
                        '<span id="post{}">'.format(self.post_id), body)
                    self.assertNotIn(HIDDEN_MARKER, body)

    def test_other_posts_stay_visible(self):
        self.hide(self.report_id)
        for path in self.FEEDS:
            with self.subTest(path):
                self.assertIn('<span id="post{}">'.format(self.other_id),
                              self.body(path))

    def test_author_still_sees_the_post_with_the_marker(self):
        self.hide(self.report_id)
        for path in ['/explore', '/user/author', '/index',
                     '/search?q=post']:
            with self.subTest(path):
                body = self.body(path, self.author)
                self.assertIn('<span id="post{}">'.format(self.post_id), body)
                self.assertEqual(body.count(HIDDEN_MARKER), 1)
                self.assertIsNone(self.link(body, self.post_id))

    def test_author_sees_a_hidden_post_they_saved(self):
        self.add_bookmark(self.post_id, 'author')
        self.hide(self.report_id)
        body = self.body('/saved', self.author)
        self.assertIn('<span id="post{}">'.format(self.post_id), body)
        self.assertIn(HIDDEN_MARKER, body)

    def test_hide_resolves_every_open_report_on_the_post(self):
        second = self.add_report(self.post_id, reporter='mod')
        self.hide(self.report_id)
        self.assertEqual(self.statuses(), ['hidden', 'hidden'])
        response = self.hide(second)
        self.assert_redirect(response, '/reports')
        self.assertEqual(self.statuses(), ['hidden', 'hidden'])

    def test_dismiss_resolves_the_report_and_flashes(self):
        response = self.mod.post(
            '/reports/{}/dismiss'.format(self.report_id),
            follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('The report has been dismissed.', body)
        self.assertEqual(self.queue_ids(body, 'dismiss'), [])
        self.assertEqual(self.statuses(), ['dismissed'])

    def test_dismiss_leaves_the_post_visible(self):
        self.assert_redirect(self.dismiss(self.report_id), '/reports')
        self.assertFalse(self.is_hidden(self.post_id))
        for path in self.FEEDS:
            with self.subTest(path):
                body = self.body(path)
                self.assertIn('<span id="post{}">'.format(self.post_id), body)
                self.assertNotIn(HIDDEN_MARKER, body)

    def test_dismiss_keeps_other_open_reports(self):
        second = self.add_report(self.post_id, reporter='mod')
        self.dismiss(self.report_id)
        self.assertEqual(self.statuses(), ['dismissed', 'open'])
        body = self.body('/reports', self.mod)
        self.assertEqual(self.queue_ids(body, 'dismiss'), [second])

    def test_resolving_twice_flashes_already_resolved(self):
        self.hide(self.report_id)
        for action in (self.hide, self.dismiss):
            with self.subTest(action.__name__):
                response = self.mod.post(
                    '/reports/{}/{}'.format(self.report_id,
                                            action.__name__),
                    follow_redirects=True)
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                self.assertIn(ALREADY_RESOLVED, body)
        self.assertEqual(self.statuses(), ['hidden'])

    def test_dismissing_a_resolved_report_does_not_change_it(self):
        self.dismiss(self.report_id)
        response = self.mod.post('/reports/{}/hide'.format(self.report_id),
                                 follow_redirects=True)
        self.assertIn(ALREADY_RESOLVED, response.get_data(as_text=True))
        self.assertEqual(self.statuses(), ['dismissed'])
        self.assertFalse(self.is_hidden(self.post_id))

    def test_already_resolved_goes_back_to_the_queue(self):
        self.dismiss(self.report_id)
        self.assert_redirect(self.hide(self.report_id), '/reports')
        self.assert_redirect(self.dismiss(self.report_id), '/reports')

    def test_unknown_report_is_404(self):
        for action in (self.hide, self.dismiss):
            with self.subTest(action.__name__):
                self.assertEqual(action(999).status_code, 404)
        self.assertEqual(self.mod.post('/reports/abc/hide').status_code, 404)
        self.assertEqual(self.statuses(), ['open'])

    def test_queue_shows_the_report_until_resolved(self):
        self.assertEqual(self.queue_ids(self.body('/reports', self.mod),
                                        'hide'), [self.report_id])
        self.hide(self.report_id)
        self.assertIn(EMPTY_QUEUE, self.body('/reports', self.mod))


if __name__ == '__main__':
    unittest.main(verbosity=2)

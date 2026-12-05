#!/usr/bin/env python
from base64 import b64encode
from datetime import datetime, timedelta
import unittest
from urllib.parse import parse_qs, urlsplit
import sqlalchemy as sa
from app import create_app, db
from app.models import (REPORT_DISMISSED, REPORT_HIDDEN, REPORT_OPEN, Post,
                        Report, User)
from config import Config

T0 = datetime(2026, 12, 1, 9, 0, 0)

MSG_NOT_OBJECT = 'must include a JSON object with a reason field'
MSG_BAD_REASON = 'reason must be one of: spam, harassment, other'
MSG_BAD_NOTE = 'note must be a string'
MSG_LONG_NOTE = 'note must be at most 300 characters'
MSG_OWN_POST = 'you cannot report your own post'
MSG_REPEAT = 'you have already reported this post'
MSG_RESOLVED = 'report has already been resolved'


class ReportApiTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


def split_link(url):
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    return parts.path, query


class ReportApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(ReportApiTestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.author = self.add_user('author')
        self.susan = self.add_user('susan')
        self.john = self.add_user('john')
        self.mod = self.add_user('mod', moderator=True)
        self.mod2 = self.add_user('mod2', moderator=True)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, moderator=False):
        u = User(username=username, email=username + '@example.com',
                 is_moderator=moderator)
        u.set_password('test-password')
        db.session.add(u)
        db.session.commit()
        return u

    def add_post(self, body='hello', author=None):
        p = Post(body=body, author=author or self.author)
        db.session.add(p)
        db.session.commit()
        return p

    def add_report(self, reporter, post, minutes=0, reason='spam', note=None):
        # Bypasses User.report_post so a test can choose the timestamp.
        r = Report(reporter=reporter, post=post, reason=reason, note=note,
                   timestamp=T0 + timedelta(minutes=minutes))
        db.session.add(r)
        db.session.commit()
        return r

    def report_rows(self):
        query = sa.select(Report.reporter_id, Report.post_id, Report.reason,
                          Report.note, Report.status).order_by(Report.id)
        return [tuple(row) for row in db.session.execute(query)]

    def statuses(self):
        query = sa.select(Report.id, Report.status).order_by(Report.id)
        return [tuple(row) for row in db.session.execute(query)]

    def is_hidden(self, post):
        db.session.expire_all()
        return db.session.get(Post, post.id).hidden

    def token(self, user):
        credentials = b64encode(
            (user.username + ':test-password').encode()).decode()
        response = self.client.post(
            '/api/tokens', headers={'Authorization': 'Basic ' + credentials})
        self.assertEqual(response.status_code, 200)
        return response.get_json()['token']

    def auth(self, user):
        return {'Authorization': 'Bearer ' + self.token(user)}

    def report(self, post_id, user=None, **body):
        return self.client.post('/api/posts/%s/report' % post_id,
                                headers=self.auth(user or self.susan),
                                json=body)

    def get(self, url, user=None):
        return self.client.get(url, headers=self.auth(user or self.mod))

    def hide(self, report_id, user=None):
        return self.client.post('/api/reports/%s/hide' % report_id,
                                headers=self.auth(user or self.mod))

    def dismiss(self, report_id, user=None):
        return self.client.post('/api/reports/%s/dismiss' % report_id,
                                headers=self.auth(user or self.mod))

    def search(self, q, user):
        response = self.get('/api/posts/search?q=' + q, user)
        self.assertEqual(response.status_code, 200)
        return [item['body'] for item in response.get_json()['items']]

    def assert_error(self, response, status, error, message=None):
        self.assertEqual(response.status_code, status)
        expected = {'error': error}
        if message is not None:
            expected['message'] = message
        self.assertEqual(response.get_json(), expected)

    def assert_bad_request(self, response, message):
        self.assert_error(response, 400, 'Bad Request', message)

    def assert_forbidden(self, response):
        self.assert_error(response, 403, 'Forbidden')

    def assert_not_found(self, response):
        self.assert_error(response, 404, 'Not Found')

    def ids(self, response):
        self.assertEqual(response.status_code, 200)
        return [item['id'] for item in response.get_json()['items']]


class AuthTests(ReportApiCase):
    def test_all_routes_require_a_token(self):
        p = self.add_post()
        r = self.add_report(self.susan, p)
        for method, url in [
                ('post', '/api/posts/%d/report' % p.id),
                ('get', '/api/reports'),
                ('post', '/api/reports/%d/hide' % r.id),
                ('post', '/api/reports/%d/dismiss' % r.id)]:
            for headers in [{}, {'Authorization': 'Bearer not-a-token'}]:
                response = getattr(self.client, method)(url, headers=headers)
                self.assert_error(response, 401, 'Unauthorized')
        self.assertEqual(self.statuses(), [(r.id, REPORT_OPEN)])
        self.assertFalse(self.is_hidden(p))

    def test_a_token_is_checked_before_anything_is_looked_up(self):
        for url in ['/api/posts/999/report', '/api/reports/999/hide',
                    '/api/reports/999/dismiss']:
            self.assert_error(self.client.post(url), 401, 'Unauthorized')

    def test_revoked_token_is_refused(self):
        headers = self.auth(self.mod)
        self.client.delete('/api/tokens', headers=headers)
        self.assert_error(self.client.get('/api/reports', headers=headers),
                          401, 'Unauthorized')


class ReportPostTests(ReportApiCase):
    def test_valid_report_returns_201_and_the_report(self):
        p = self.add_post('a post')
        response = self.report(p.id, reason='spam', note='buy my stuff')
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        report = db.session.scalars(sa.select(Report)).one()
        self.assertEqual(data['id'], report.id)
        self.assertEqual(data['post'], {
            'id': p.id, 'body': 'a post',
            'author': {'id': self.author.id, 'username': 'author'}})
        self.assertEqual(data['reporter'],
                         {'id': self.susan.id, 'username': 'susan'})
        self.assertEqual(data['reason'], 'spam')
        self.assertEqual(data['note'], 'buy my stuff')
        self.assertEqual(data['status'], REPORT_OPEN)
        self.assertIn('timestamp', data)
        self.assertEqual(
            self.report_rows(),
            [(self.susan.id, p.id, 'spam', 'buy my stuff', REPORT_OPEN)])

    def test_each_reason_is_accepted(self):
        for reason in ('spam', 'harassment', 'other'):
            p = self.add_post(reason)
            response = self.report(p.id, reason=reason)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.get_json()['reason'], reason)

    def test_reason_is_case_insensitive_and_stored_lowercase(self):
        p1, p2 = self.add_post('one'), self.add_post('two')
        self.assertEqual(
            self.report(p1.id, reason='SPAM').get_json()['reason'], 'spam')
        self.assertEqual(
            self.report(p2.id, reason='Harassment').get_json()['reason'],
            'harassment')
        self.assertEqual([row[2] for row in self.report_rows()],
                         ['spam', 'harassment'])

    def test_note_is_optional(self):
        for body in [{}, {'note': None}]:
            p = self.add_post()
            response = self.report(p.id, reason='other', **body)
            self.assertEqual(response.status_code, 201)
            self.assertIsNone(response.get_json()['note'])
        self.assertEqual([row[3] for row in self.report_rows()], [None, None])

    def test_note_is_trimmed_and_a_blank_note_is_stored_as_null(self):
        p1, p2 = self.add_post('one'), self.add_post('two')
        response = self.report(p1.id, reason='spam', note='  padded \n')
        self.assertEqual(response.get_json()['note'], 'padded')
        response = self.report(p2.id, reason='spam', note='   ')
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.get_json()['note'])
        self.assertEqual([row[3] for row in self.report_rows()],
                         ['padded', None])

    def test_note_length_limit_applies_to_the_trimmed_note(self):
        p1, p2, p3 = (self.add_post(b) for b in ('one', 'two', 'three'))
        response = self.report(p1.id, reason='spam', note='x' * 300)
        self.assertEqual(response.status_code, 201)
        response = self.report(p2.id, reason='spam',
                               note='  ' + 'y' * 300 + '  ')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['note'], 'y' * 300)
        response = self.report(p3.id, reason='spam', note='z' * 301)
        self.assert_bad_request(response, MSG_LONG_NOTE)
        self.assertEqual(len(self.report_rows()), 2)

    def test_bad_note_type_is_a_400(self):
        p = self.add_post()
        for note in (123, ['spam'], {'text': 'x'}, True):
            response = self.report(p.id, reason='spam', note=note)
            self.assert_bad_request(response, MSG_BAD_NOTE)
        self.assertEqual(self.report_rows(), [])

    def test_bad_reason_is_a_400(self):
        p = self.add_post()
        for body in [{}, {'reason': None}, {'reason': ''}, {'reason': 'rude'},
                     {'reason': 123}, {'reason': ['spam']},
                     {'reason': ' spam'}, {'note': 'no reason given'}]:
            response = self.report(p.id, **body)
            self.assert_bad_request(response, MSG_BAD_REASON)
        self.assertEqual(self.report_rows(), [])

    def test_a_body_that_is_not_a_json_object_is_a_400(self):
        p = self.add_post()
        headers = self.auth(self.susan)
        url = '/api/posts/%d/report' % p.id
        for kwargs in [{}, {'json': ['spam']}, {'json': 'spam'},
                       {'json': None}, {'data': 'reason=spam'},
                       {'data': '{not json',
                        'content_type': 'application/json'}]:
            response = self.client.post(url, headers=headers, **kwargs)
            self.assert_bad_request(response, MSG_NOT_OBJECT)
        self.assertEqual(self.report_rows(), [])

    def test_reporting_your_own_post_is_a_400(self):
        p = self.add_post()
        response = self.report(p.id, self.author, reason='spam')
        self.assert_bad_request(response, MSG_OWN_POST)
        self.assertEqual(self.report_rows(), [])

    def test_reporting_a_post_twice_is_a_400(self):
        p = self.add_post()
        self.assertEqual(self.report(p.id, reason='spam').status_code, 201)
        response = self.report(p.id, reason='harassment', note='again')
        self.assert_bad_request(response, MSG_REPEAT)
        self.assertEqual(self.report_rows(),
                         [(self.susan.id, p.id, 'spam', None, REPORT_OPEN)])

    def test_a_report_cannot_be_repeated_after_it_was_resolved(self):
        p = self.add_post()
        r = self.add_report(self.susan, p)
        self.assertEqual(self.dismiss(r.id).status_code, 200)
        response = self.report(p.id, reason='spam')
        self.assert_bad_request(response, MSG_REPEAT)
        self.assertEqual(len(self.report_rows()), 1)

    def test_different_users_can_report_the_same_post(self):
        p = self.add_post()
        self.assertEqual(self.report(p.id, reason='spam').status_code, 201)
        self.assertEqual(
            self.report(p.id, self.john, reason='other').status_code, 201)
        self.assertEqual(len(self.report_rows()), 2)

    def test_one_user_can_report_different_posts(self):
        p1, p2 = self.add_post('one'), self.add_post('two')
        self.assertEqual(self.report(p1.id, reason='spam').status_code, 201)
        self.assertEqual(self.report(p2.id, reason='spam').status_code, 201)

    def test_unknown_post_is_a_404(self):
        self.assert_not_found(self.report(999, reason='spam'))
        self.assertEqual(self.report_rows(), [])

    def test_a_hidden_post_is_a_404_for_other_users(self):
        p = self.add_post()
        p.hidden = True
        db.session.commit()
        self.assert_not_found(self.report(p.id, reason='spam'))
        self.assert_not_found(self.report(p.id, self.mod, reason='spam'))
        self.assertEqual(self.report_rows(), [])

    def test_the_visibility_check_comes_before_the_body_is_read(self):
        p = self.add_post()
        p.hidden = True
        db.session.commit()
        headers = self.auth(self.susan)
        for url in ['/api/posts/%d/report' % p.id, '/api/posts/999/report']:
            response = self.client.post(url, headers=headers, data='nope')
            self.assert_not_found(response)
            response = self.client.post(url, headers=headers,
                                        json={'reason': 'rude'})
            self.assert_not_found(response)

    def test_the_author_of_a_hidden_post_still_gets_the_own_post_error(self):
        p = self.add_post()
        p.hidden = True
        db.session.commit()
        response = self.report(p.id, self.author, reason='spam')
        self.assert_bad_request(response, MSG_OWN_POST)

    def test_a_reporter_loses_access_once_the_post_is_hidden(self):
        p = self.add_post()
        r = self.add_report(self.susan, p)
        self.assertEqual(self.hide(r.id).status_code, 200)
        self.assert_not_found(self.report(p.id, reason='spam'))

    def test_a_report_is_visible_in_the_moderator_list(self):
        p = self.add_post('flagged')
        self.report(p.id, reason='harassment', note='rude')
        items = self.get('/api/reports').get_json()['items']
        self.assertEqual([i['post']['body'] for i in items], ['flagged'])
        self.assertEqual(items[0]['reporter']['username'], 'susan')
        self.assertEqual(items[0]['note'], 'rude')


class ListTests(ReportApiCase):
    def test_empty_list(self):
        response = self.get('/api/reports')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 0, 'total_items': 0})
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

    def test_open_reports_are_listed_oldest_first(self):
        p1, p2, p3 = (self.add_post(b) for b in ('one', 'two', 'three'))
        late = self.add_report(self.susan, p1, minutes=30)
        early = self.add_report(self.susan, p2, minutes=10)
        middle = self.add_report(self.john, p3, minutes=20)
        data = self.get('/api/reports').get_json()
        self.assertEqual([i['id'] for i in data['items']],
                         [early.id, middle.id, late.id])
        self.assertEqual(data['_meta']['total_items'], 3)
        self.assertEqual(data['_meta']['total_pages'], 1)

    def test_items_are_report_dicts(self):
        p = self.add_post('flagged')
        r = self.add_report(self.susan, p, reason='other', note='odd')
        item = self.get('/api/reports').get_json()['items'][0]
        self.assertEqual(item['id'], r.id)
        self.assertEqual(item['post']['body'], 'flagged')
        self.assertEqual(item['post']['author']['username'], 'author')
        self.assertEqual(item['reporter']['username'], 'susan')
        self.assertEqual(item['reason'], 'other')
        self.assertEqual(item['note'], 'odd')
        self.assertEqual(item['status'], REPORT_OPEN)

    def test_ties_on_the_timestamp_fall_back_to_the_id(self):
        p1, p2 = self.add_post('one'), self.add_post('two')
        first = self.add_report(self.susan, p1, minutes=5)
        second = self.add_report(self.john, p2, minutes=5)
        self.assertEqual(self.ids(self.get('/api/reports')),
                         [first.id, second.id])

    def test_resolved_reports_leave_the_list(self):
        p1, p2, p3 = (self.add_post(b) for b in ('one', 'two', 'three'))
        hidden = self.add_report(self.susan, p1, minutes=1)
        dismissed = self.add_report(self.susan, p2, minutes=2)
        still_open = self.add_report(self.susan, p3, minutes=3)
        self.assertEqual(self.hide(hidden.id).status_code, 200)
        self.assertEqual(self.dismiss(dismissed.id).status_code, 200)
        data = self.get('/api/reports').get_json()
        self.assertEqual([i['id'] for i in data['items']], [still_open.id])
        self.assertEqual(data['_meta']['total_items'], 1)

    def test_hiding_a_post_resolves_every_open_report_on_it(self):
        p = self.add_post()
        first = self.add_report(self.susan, p, minutes=1)
        self.add_report(self.john, p, minutes=2)
        self.assertEqual(self.hide(first.id).status_code, 200)
        self.assertEqual(self.ids(self.get('/api/reports')), [])

    def test_pages_and_links(self):
        posts = [self.add_post('post %d' % i) for i in range(12)]
        order = [3, 11, 0, 7, 5, 9, 1, 10, 2, 8, 4, 6]
        reports = {}
        for minutes, index in enumerate(order):
            reports[index] = self.add_report(self.susan, posts[index],
                                             minutes=minutes)
        expected = [reports[index].id for index in order]

        response = self.get('/api/reports')
        data = response.get_json()
        self.assertEqual(self.ids(response), expected[:10])
        self.assertEqual(data['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 2, 'total_items': 12})
        self.assertEqual(split_link(data['_links']['self']),
                         ('/api/reports', {'page': '1', 'per_page': '10'}))
        self.assertEqual(split_link(data['_links']['next']),
                         ('/api/reports', {'page': '2', 'per_page': '10'}))
        self.assertIsNone(data['_links']['prev'])

        response = self.get('/api/reports?page=2')
        data = response.get_json()
        self.assertEqual(self.ids(response), expected[10:])
        self.assertIsNone(data['_links']['next'])
        self.assertEqual(split_link(data['_links']['prev']),
                         ('/api/reports', {'page': '1', 'per_page': '10'}))

    def test_per_page_is_honoured_and_capped_at_100(self):
        for i in range(3):
            self.add_report(self.susan, self.add_post('post %d' % i),
                            minutes=i)
        data = self.get('/api/reports?per_page=2').get_json()
        self.assertEqual(len(data['items']), 2)
        self.assertEqual(data['_meta']['per_page'], 2)
        self.assertEqual(data['_meta']['total_pages'], 2)
        data = self.get('/api/reports?per_page=1000').get_json()
        self.assertEqual(data['_meta']['per_page'], 100)
        self.assertEqual(len(data['items']), 3)

    def test_a_page_past_the_end_is_empty(self):
        self.add_report(self.susan, self.add_post())
        data = self.get('/api/reports?page=5').get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta']['total_items'], 1)

    def test_the_post_and_reporter_are_loaded_with_the_page(self):
        def count_queries(n):
            for i in range(n):
                self.add_report(
                    self.add_user('reporter%d_%d' % (n, i)),
                    self.add_post('post %d_%d' % (n, i)), minutes=i)
            headers = self.auth(self.mod)
            statements = []

            def record(conn, cursor, statement, *args):
                statements.append(statement)

            sa.event.listen(db.engine, 'before_cursor_execute', record)
            try:
                response = self.client.get('/api/reports?per_page=100',
                                           headers=headers)
            finally:
                sa.event.remove(db.engine, 'before_cursor_execute', record)
            self.assertEqual(response.status_code, 200)
            return len(statements)

        small = count_queries(1)
        large = count_queries(5)
        self.assertEqual(small, large)

    def test_non_moderators_get_403(self):
        self.add_report(self.susan, self.add_post())
        for user in (self.author, self.susan, self.john):
            self.assert_forbidden(self.get('/api/reports', user))

    def test_any_moderator_can_list(self):
        r = self.add_report(self.susan, self.add_post())
        self.assertEqual(self.ids(self.get('/api/reports', self.mod2)), [r.id])


class ResolveTests(ReportApiCase):
    def test_hide_returns_the_updated_report_and_hides_the_post(self):
        p = self.add_post('flagged')
        r = self.add_report(self.susan, p, reason='harassment', note='rude')
        response = self.hide(r.id)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['id'], r.id)
        self.assertEqual(data['status'], REPORT_HIDDEN)
        self.assertEqual(data['post']['id'], p.id)
        self.assertEqual(data['reason'], 'harassment')
        self.assertEqual(data['note'], 'rude')
        self.assertTrue(self.is_hidden(p))

    def test_hide_resolves_every_open_report_on_the_post_only(self):
        p, other = self.add_post('one'), self.add_post('two')
        first = self.add_report(self.susan, p, minutes=1)
        second = self.add_report(self.john, p, minutes=2)
        elsewhere = self.add_report(self.susan, other, minutes=3)
        self.assertEqual(self.hide(first.id).status_code, 200)
        self.assertEqual(self.statuses(), [(first.id, REPORT_HIDDEN),
                                           (second.id, REPORT_HIDDEN),
                                           (elsewhere.id, REPORT_OPEN)])
        self.assertTrue(self.is_hidden(p))
        self.assertFalse(self.is_hidden(other))

    def test_a_hidden_post_leaves_search_for_others_but_not_its_author(self):
        p = self.add_post('zebra crossing')
        self.add_post('zebra herd', self.john)
        r = self.add_report(self.susan, p)
        self.assertEqual(sorted(self.search('zebra', self.susan)),
                         ['zebra crossing', 'zebra herd'])
        self.assertEqual(self.hide(r.id).status_code, 200)
        self.assertEqual(self.search('zebra', self.susan), ['zebra herd'])
        self.assertEqual(self.search('zebra', self.mod), ['zebra herd'])
        self.assertEqual(sorted(self.search('zebra', self.author)),
                         ['zebra crossing', 'zebra herd'])

    def test_dismiss_returns_the_updated_report_and_keeps_the_post(self):
        p = self.add_post('zebra crossing')
        r = self.add_report(self.susan, p)
        response = self.dismiss(r.id)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['id'], r.id)
        self.assertEqual(data['status'], REPORT_DISMISSED)
        self.assertFalse(self.is_hidden(p))
        self.assertEqual(self.search('zebra', self.susan), ['zebra crossing'])

    def test_dismiss_resolves_only_that_report(self):
        p = self.add_post()
        first = self.add_report(self.susan, p, minutes=1)
        second = self.add_report(self.john, p, minutes=2)
        self.assertEqual(self.dismiss(first.id).status_code, 200)
        self.assertEqual(self.statuses(), [(first.id, REPORT_DISMISSED),
                                           (second.id, REPORT_OPEN)])
        self.assertEqual(self.ids(self.get('/api/reports')), [second.id])

    def test_a_resolved_report_cannot_be_resolved_again(self):
        p = self.add_post()
        for first, second in [('hide', 'hide'), ('hide', 'dismiss'),
                              ('dismiss', 'hide'), ('dismiss', 'dismiss')]:
            r = self.add_report(self.add_user('u_%s_%s' % (first, second)), p)
            self.assertEqual(getattr(self, first)(r.id).status_code, 200)
            response = getattr(self, second)(r.id)
            self.assert_bad_request(response, MSG_RESOLVED)

    def test_a_failed_second_resolve_leaves_the_first_outcome_alone(self):
        p = self.add_post()
        r = self.add_report(self.susan, p)
        self.assertEqual(self.dismiss(r.id).status_code, 200)
        self.assert_bad_request(self.hide(r.id), MSG_RESOLVED)
        self.assertEqual(self.statuses(), [(r.id, REPORT_DISMISSED)])
        self.assertFalse(self.is_hidden(p))

    def test_a_report_resolved_by_hiding_its_post_cannot_be_hidden_again(self):
        p = self.add_post()
        first = self.add_report(self.susan, p, minutes=1)
        second = self.add_report(self.john, p, minutes=2)
        self.assertEqual(self.hide(first.id).status_code, 200)
        self.assert_bad_request(self.hide(second.id), MSG_RESOLVED)
        self.assert_bad_request(self.dismiss(second.id), MSG_RESOLVED)

    def test_another_moderator_can_resolve(self):
        r = self.add_report(self.susan, self.add_post())
        self.assertEqual(self.dismiss(r.id, self.mod2).status_code, 200)

    def test_unknown_report_is_a_404_for_a_moderator(self):
        self.assert_not_found(self.hide(999))
        self.assert_not_found(self.dismiss(999))

    def test_non_moderators_get_403_on_hide_and_dismiss(self):
        p = self.add_post()
        r = self.add_report(self.susan, p)
        for user in (self.author, self.susan, self.john):
            self.assert_forbidden(self.hide(r.id, user))
            self.assert_forbidden(self.dismiss(r.id, user))
        self.assertEqual(self.statuses(), [(r.id, REPORT_OPEN)])
        self.assertFalse(self.is_hidden(p))

    def test_non_moderators_get_403_even_for_unknown_ids(self):
        for user in (self.author, self.susan, self.john):
            self.assert_forbidden(self.hide(999, user))
            self.assert_forbidden(self.dismiss(999, user))
            self.assert_forbidden(self.get('/api/reports', user))


class ExistingRoutesTests(ReportApiCase):
    def test_the_post_dict_gains_no_moderation_fields(self):
        p = self.add_post()
        self.assertEqual(set(p.to_dict()),
                         {'id', 'body', 'timestamp', 'language', 'author'})


if __name__ == '__main__':
    unittest.main(verbosity=2)

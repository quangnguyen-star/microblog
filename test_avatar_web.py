#!/usr/bin/env python
from hashlib import md5
from io import BytesIO
import re
import unittest
from PIL import Image
import sqlalchemy as sa
from app import create_app, db
from app.avatars import AVATAR_MAX_BYTES, process_avatar
from app.main.forms import EditProfileForm, PostForm
from app.models import Post, User
from config import Config

MSG_SAVED = 'Your changes have been saved.'
MSG_REMOVED = 'Your picture has been removed.'
MSG_BAD_IMAGE = 'Please upload a PNG or JPEG image.'
MSG_TOO_LARGE = 'The picture must be 2 MB or smaller.'
HTML = {'Accept': 'text/html'}
JSON = {'Accept': 'application/json'}


class AvatarWebTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class AvatarWebCsrfTestConfig(AvatarWebTestConfig):
    WTF_CSRF_ENABLED = True


def encode(image, fmt):
    out = BytesIO()
    image.save(out, fmt)
    return out.getvalue()


def png(colour=(200, 30, 30), size=(300, 300)):
    return encode(Image.new('RGB', size, colour), 'PNG')


def jpeg(colour=(30, 30, 200), size=(300, 200)):
    return encode(Image.new('RGB', size, colour), 'JPEG')


def decode(data):
    image = Image.open(BytesIO(data))
    image.load()
    return image


def upload(data, name='me.png'):
    return (BytesIO(data), name)


class AvatarWebCase(unittest.TestCase):
    """Requests run in their own app contexts: Flask-Login keeps the current
    user on ``g``, so a context pushed for the whole test would leak one
    client's identity into the next request."""

    config_class = AvatarWebTestConfig

    def setUp(self):
        self.app = create_app(self.config_class)
        with self.app.app_context():
            db.create_all()
            for username in ['john', 'susan']:
                u = User(username=username, email=username + '@example.com')
                u.set_password('cat')
                db.session.add(u)
            db.session.commit()
        self.client = self.login('john')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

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

    def user_id(self, username):
        with self.app.app_context():
            return db.session.scalar(sa.select(User.id).where(
                User.username == username))

    def give_avatar(self, username, data=None):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            user.set_avatar(process_avatar(data or png()))
            db.session.commit()

    def stored(self, username):
        """(avatar bytes, avatar_updated_at, about_me) of a user."""
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            return user.avatar_data, user.avatar_updated_at, user.about_me

    def has_avatar(self, username):
        return self.stored(username)[0] is not None

    def set_about_me(self, username, text):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            user.about_me = text
            db.session.commit()

    def post_profile(self, avatar=None, client=None, headers=None, **fields):
        data = dict(fields)
        if avatar is not None:
            data['avatar'] = avatar
        return (client or self.client).post(
            '/edit_profile', data=data, content_type='multipart/form-data',
            headers=headers or HTML, follow_redirects=True)

    def body(self, path, client=None):
        response = (client or self.client).get(path, headers=HTML)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)


class AvatarImageRouteTests(AvatarWebCase):
    def test_unknown_user_is_404(self):
        self.assertEqual(self.client.get('/avatar/999').status_code, 404)

    def test_user_without_upload_is_404(self):
        john = self.user_id('john')
        self.assertEqual(self.client.get(f'/avatar/{john}').status_code, 404)
        self.assertEqual(
            self.client.get(f'/avatar/{john}?s=70').status_code, 404)

    def test_image_needs_no_login(self):
        self.give_avatar('john')
        response = self.app.test_client().get(
            f'/avatar/{self.user_id("john")}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/png')

    def test_anonymous_request_for_missing_picture_is_404_not_login(self):
        response = self.app.test_client().get(
            f'/avatar/{self.user_id("susan")}')
        self.assertEqual(response.status_code, 404)

    def test_default_is_the_stored_256_png(self):
        self.give_avatar('john')
        response = self.client.get(f'/avatar/{self.user_id("john")}')
        image = decode(response.data)
        self.assertEqual(image.format, 'PNG')
        self.assertEqual(image.size, (256, 256))
        self.assertEqual(response.data, self.stored('john')[0])

    def test_size_parameter_resizes(self):
        self.give_avatar('john')
        john = self.user_id('john')
        for size in (16, 64, 70, 96, 128, 255, 256):
            with self.subTest(size=size):
                response = self.client.get(f'/avatar/{john}?s={size}')
                self.assertEqual(response.status_code, 200)
                image = decode(response.data)
                self.assertEqual(image.format, 'PNG')
                self.assertEqual(image.size, (size, size))

    def test_bad_or_missing_size_falls_back_to_256(self):
        self.give_avatar('john')
        john = self.user_id('john')
        for query in ('', '?s=', '?s=abc', '?s=15', '?s=0', '?s=-70',
                      '?s=257', '?s=4096', '?s=70.5'):
            with self.subTest(query=query):
                image = decode(
                    self.client.get(f'/avatar/{john}{query}').data)
                self.assertEqual(image.size, (256, 256))

    def test_response_is_cacheable_with_an_etag(self):
        self.give_avatar('john')
        response = self.client.get(f'/avatar/{self.user_id("john")}?s=70')
        self.assertTrue(response.cache_control.public)
        self.assertEqual(response.cache_control.max_age, 86400)
        self.assertTrue(response.headers['ETag'].startswith('"'))

    def test_matching_if_none_match_is_304_with_no_body(self):
        self.give_avatar('john')
        path = f'/avatar/{self.user_id("john")}?s=70'
        etag = self.client.get(path).headers['ETag']
        for header in (etag, 'W/' + etag, '*', '"other", ' + etag):
            with self.subTest(header=header):
                response = self.client.get(
                    path, headers={'If-None-Match': header})
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.data, b'')
                self.assertEqual(response.headers['ETag'], etag)
                self.assertTrue(response.cache_control.public)

    def test_other_etag_gets_the_picture(self):
        self.give_avatar('john')
        path = f'/avatar/{self.user_id("john")}?s=70'
        response = self.client.get(path, headers={'If-None-Match': '"nope"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(decode(response.data).size, (70, 70))

    def test_etag_depends_on_size(self):
        self.give_avatar('john')
        john = self.user_id('john')
        small = self.client.get(f'/avatar/{john}?s=70').headers['ETag']
        large = self.client.get(f'/avatar/{john}?s=96').headers['ETag']
        self.assertNotEqual(small, large)
        response = self.client.get(
            f'/avatar/{john}?s=96', headers={'If-None-Match': small})
        self.assertEqual(response.status_code, 200)

    def test_new_upload_changes_the_etag(self):
        self.give_avatar('john')
        path = f'/avatar/{self.user_id("john")}?s=70'
        old = self.client.get(path).headers['ETag']
        self.give_avatar('john', png((10, 200, 10)))
        response = self.client.get(path, headers={'If-None-Match': old})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers['ETag'], old)

    def test_removed_picture_is_404_again(self):
        self.give_avatar('john')
        john = self.user_id('john')
        self.client.post('/edit_profile/remove_avatar')
        self.assertEqual(self.client.get(f'/avatar/{john}').status_code, 404)

    def test_each_user_gets_their_own_picture(self):
        self.give_avatar('john', png((255, 0, 0)))
        self.give_avatar('susan', png((0, 0, 255)))
        for username, expected in (('john', (255, 0, 0)),
                                   ('susan', (0, 0, 255))):
            with self.subTest(username=username):
                image = decode(self.client.get(
                    f'/avatar/{self.user_id(username)}').data)
                pixel = image.convert('RGB').getpixel((128, 128))
                self.assertTrue(all(abs(a - b) <= 8
                                    for a, b in zip(pixel, expected)))


class EditProfileUploadTests(AvatarWebCase):
    def test_form_is_multipart_with_the_picture_field(self):
        body = self.body('/edit_profile')
        self.assertIn('enctype="multipart/form-data"', body)
        self.assertIn('type="file"', body)
        self.assertRegex(
            body, r'<label[^>]*for="avatar"[^>]*>Profile picture</label>')

    def test_valid_png_is_stored_and_the_page_confirms(self):
        response = self.post_profile(
            avatar=upload(png()), username='john', about_me='hi')
        self.assertEqual(response.status_code, 200)
        self.assertIn(MSG_SAVED, response.get_data(as_text=True))
        data = self.stored('john')[0]
        image = decode(data)
        self.assertEqual((image.format, image.size), ('PNG', (256, 256)))

    def test_valid_jpeg_is_stored_as_png(self):
        response = self.post_profile(
            avatar=upload(jpeg(), 'me.jpg'), username='john', about_me='')
        self.assertIn(MSG_SAVED, response.get_data(as_text=True))
        image = decode(self.stored('john')[0])
        self.assertEqual((image.format, image.size), ('PNG', (256, 256)))

    def test_successful_upload_redirects_to_edit_profile(self):
        response = self.client.post(
            '/edit_profile', content_type='multipart/form-data',
            data={'username': 'john', 'about_me': '',
                  'avatar': upload(png())})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/edit_profile')

    def test_username_and_about_me_are_saved_with_the_picture(self):
        self.post_profile(avatar=upload(png()), username='johnny',
                          about_me='new bio')
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == 'johnny'))
            self.assertEqual(user.about_me, 'new bio')
            self.assertTrue(user.has_avatar)

    def test_only_the_file_keeps_username_and_about_me(self):
        self.set_about_me('john', 'my bio')
        response = self.post_profile(avatar=upload(png()))
        self.assertIn(MSG_SAVED, response.get_data(as_text=True))
        self.assertIsNotNone(self.stored('john')[0])
        self.assertEqual(self.stored('john')[2], 'my bio')
        self.assertIsNotNone(self.user_id('john'))

    def test_prefilled_fields_with_only_a_file_keep_the_values(self):
        self.set_about_me('john', 'my bio')
        self.post_profile(avatar=upload(png()), username='john',
                          about_me='my bio')
        self.assertEqual(self.stored('john')[2], 'my bio')
        self.assertTrue(self.has_avatar('john'))

    def test_wrong_type_shows_the_error_and_saves_nothing(self):
        self.set_about_me('john', 'my bio')
        response = self.post_profile(
            avatar=upload(b'just some text, not a picture', 'fake.png'),
            username='johnny', about_me='unsaved')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(MSG_BAD_IMAGE, body)
        self.assertIn('invalid-feedback', body)
        self.assertNotIn(MSG_SAVED, body)
        self.assertFalse(self.has_avatar('john'))
        self.assertEqual(self.stored('john')[2], 'my bio')
        self.assertIsNotNone(self.user_id('john'))
        with self.app.app_context():
            self.assertIsNone(db.session.scalar(
                sa.select(User).where(User.username == 'johnny')))

    def test_gif_is_refused(self):
        gif = encode(Image.new('P', (20, 20)), 'GIF')
        response = self.post_profile(
            avatar=upload(gif, 'anim.gif'), username='john', about_me='')
        self.assertIn(MSG_BAD_IMAGE, response.get_data(as_text=True))
        self.assertFalse(self.has_avatar('john'))

    def test_over_2_mb_shows_the_size_error_and_saves_nothing(self):
        big = png() + b'\0' * AVATAR_MAX_BYTES
        response = self.post_profile(
            avatar=upload(big), username='john', about_me='unsaved')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(MSG_TOO_LARGE, body)
        self.assertNotIn(MSG_SAVED, body)
        self.assertFalse(self.has_avatar('john'))
        self.assertNotEqual(self.stored('john')[2], 'unsaved')

    def test_refused_upload_keeps_the_existing_picture(self):
        self.give_avatar('john')
        before = self.stored('john')
        self.post_profile(avatar=upload(b'text', 'fake.png'),
                          username='john', about_me='')
        self.assertEqual(self.stored('john')[:2], before[:2])

    def test_invalid_username_saves_neither_field_nor_picture(self):
        response = self.post_profile(
            avatar=upload(png()), username='susan', about_me='unsaved')
        self.assertIn('Please use a different username.',
                      response.get_data(as_text=True))
        self.assertFalse(self.has_avatar('john'))
        self.assertNotEqual(self.stored('john')[2], 'unsaved')

    def test_no_file_changes_nothing_about_the_picture(self):
        self.give_avatar('john')
        before = self.stored('john')
        response = self.post_profile(username='john', about_me='new bio')
        self.assertIn(MSG_SAVED, response.get_data(as_text=True))
        after = self.stored('john')
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(after[2], 'new bio')

    def test_no_file_and_no_picture_stays_without_one(self):
        self.post_profile(username='john', about_me='bio')
        self.assertFalse(self.has_avatar('john'))

    def test_clearing_a_required_field_is_still_an_error(self):
        response = self.post_profile(
            avatar=upload(png()), username='', about_me='')
        self.assertIn('This field is required.',
                      response.get_data(as_text=True))
        self.assertFalse(self.has_avatar('john'))

    def test_get_prefills_username_and_about_me(self):
        self.set_about_me('john', 'my bio')
        body = self.body('/edit_profile')
        self.assertIn('value="john"', body)
        self.assertIn('my bio', body)

    def test_anonymous_edit_profile_redirects_to_login(self):
        response = self.app.test_client().post(
            '/edit_profile', content_type='multipart/form-data',
            data={'username': 'x', 'avatar': upload(png())})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_body_over_4_mb_flashes_and_redirects_back(self):
        huge = b'\0' * (4 * 1024 * 1024 + 4096)
        response = self.client.post(
            '/edit_profile', content_type='multipart/form-data',
            headers=HTML, data={'username': 'john', 'about_me': 'unsaved',
                                'avatar': upload(huge)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/edit_profile')
        self.assertIn(MSG_TOO_LARGE, self.body('/edit_profile'))
        self.assertFalse(self.has_avatar('john'))
        self.assertNotEqual(self.stored('john')[2], 'unsaved')

    def test_body_over_4_mb_is_a_json_413_for_api_clients(self):
        huge = b'\0' * (4 * 1024 * 1024 + 4096)
        response = self.client.post(
            '/edit_profile', content_type='multipart/form-data',
            headers=JSON, data={'username': 'john', 'avatar': upload(huge)})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.get_json()['message'], MSG_TOO_LARGE)
        self.assertIn('error', response.get_json())


class RemoveAvatarTests(AvatarWebCase):
    def test_get_is_405(self):
        self.give_avatar('john')
        response = self.client.get('/edit_profile/remove_avatar')
        self.assertEqual(response.status_code, 405)
        self.assertTrue(self.has_avatar('john'))

    def test_post_removes_the_picture_and_redirects(self):
        self.give_avatar('john')
        response = self.client.post('/edit_profile/remove_avatar')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/edit_profile')
        self.assertFalse(self.has_avatar('john'))
        self.assertIsNone(self.stored('john')[1])
        self.assertIn(MSG_REMOVED, self.body('/edit_profile'))

    def test_removing_when_there_is_no_picture_is_harmless(self):
        response = self.client.post('/edit_profile/remove_avatar')
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.has_avatar('john'))

    def test_only_the_signed_in_users_picture_is_removed(self):
        self.give_avatar('john')
        self.give_avatar('susan')
        self.client.post('/edit_profile/remove_avatar')
        self.assertFalse(self.has_avatar('john'))
        self.assertTrue(self.has_avatar('susan'))

    def test_anonymous_post_redirects_to_login_and_changes_nothing(self):
        self.give_avatar('john')
        response = self.app.test_client().post('/edit_profile/remove_avatar')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertTrue(self.has_avatar('john'))

    def test_button_and_note_show_only_with_an_upload(self):
        body = self.body('/edit_profile')
        self.assertNotIn('Remove picture', body)
        self.assertNotIn('PNG or JPEG, up to 2 MB', body)
        self.assertNotIn('/edit_profile/remove_avatar', body)
        self.give_avatar('john')
        body = self.body('/edit_profile')
        self.assertIn('Remove picture', body)
        self.assertIn('PNG or JPEG, up to 2 MB', body)
        self.assertIn('action="/edit_profile/remove_avatar"', body)
        self.assertIn(f'src="/avatar/{self.user_id("john")}?s=96&amp;v=',
                      body)

    def test_remove_button_has_its_own_form(self):
        self.give_avatar('john')
        body = self.body('/edit_profile')
        forms = re.findall(r'<form\b.*?</form>', body, re.S)
        remove = [f for f in forms if 'remove_avatar' in f]
        self.assertEqual(len(remove), 1)
        self.assertEqual(remove[0].count('<form'), 1)
        self.assertIn('Remove picture', remove[0])
        self.assertIn('data-testid="remove-avatar"', remove[0])
        self.assertIn('Profile picture', ''.join(
            f for f in forms if 'remove_avatar' not in f))


class RemoveAvatarCsrfTests(AvatarWebCase):
    config_class = AvatarWebCsrfTestConfig

    def test_post_without_a_token_changes_nothing(self):
        self.give_avatar('john')
        response = self.client.post('/edit_profile/remove_avatar')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/edit_profile')
        self.assertTrue(self.has_avatar('john'))

    def test_post_with_the_page_token_removes_the_picture(self):
        self.give_avatar('john')
        token = self.csrf_token(self.client, '/edit_profile')
        response = self.client.post('/edit_profile/remove_avatar',
                                    data={'csrf_token': token})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.has_avatar('john'))

    def test_upload_needs_the_token_too(self):
        response = self.post_profile(
            avatar=upload(png()), username='john', about_me='')
        self.assertNotIn(MSG_SAVED, response.get_data(as_text=True))
        self.assertFalse(self.has_avatar('john'))
        token = self.csrf_token(self.client, '/edit_profile')
        response = self.post_profile(
            avatar=upload(png()), username='john', about_me='',
            csrf_token=token)
        self.assertIn(MSG_SAVED, response.get_data(as_text=True))
        self.assertTrue(self.has_avatar('john'))


class AvatarEverywhereTests(AvatarWebCase):
    def gravatar(self, username):
        digest = md5(f'{username}@example.com'.encode()).hexdigest()
        return f'https://www.gravatar.com/avatar/{digest}'

    def add_post(self, username, body):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            db.session.add(Post(body=body, author=user))
            db.session.commit()

    def test_pages_use_the_upload_instead_of_gravatar(self):
        self.give_avatar('susan')
        self.add_post('susan', 'hello from susan')
        susan = self.user_id('susan')
        expected = {
            '/user/susan': 256,
            '/user/susan/popup': 64,
            '/explore': 70,
        }
        for path, size in expected.items():
            with self.subTest(path=path):
                body = self.body(path)
                self.assertIn(f'src="/avatar/{susan}?s={size}&amp;v=', body)
                self.assertNotIn(self.gravatar('susan'), body)

    def test_user_without_upload_keeps_the_same_gravatar(self):
        self.add_post('susan', 'hello from susan')
        for path, size in (('/user/susan', 256), ('/explore', 70),
                           ('/user/susan/popup', 64)):
            with self.subTest(path=path):
                body = self.body(path)
                self.assertIn(f'{self.gravatar("susan")}?d=identicon&amp;'
                              f's={size}', body)
                self.assertNotIn('src="/avatar/', body)

    def test_removing_the_picture_brings_gravatar_back(self):
        self.give_avatar('john')
        self.assertNotIn(self.gravatar('john'), self.body('/user/john'))
        self.client.post('/edit_profile/remove_avatar')
        body = self.body('/user/john')
        self.assertIn(self.gravatar('john'), body)
        self.assertNotIn('src="/avatar/', body)

    def test_upload_through_the_form_is_shown_on_the_profile(self):
        self.post_profile(avatar=upload(png()), username='john',
                          about_me='')
        body = self.body('/user/john')
        self.assertIn(f'src="/avatar/{self.user_id("john")}?s=256&amp;v=',
                      body)


class QuickFormTests(AvatarWebCase):
    def render(self, form):
        template = self.app.jinja_env.get_template('bootstrap_wtf.html')
        return str(template.module.quick_form(form))

    def test_forms_without_a_file_field_have_no_enctype(self):
        with self.app.test_request_context():
            html = self.render(PostForm())
        self.assertTrue(html.startswith('\n<form action="" method="post">'))
        self.assertNotIn('enctype', html)

    def test_form_with_a_file_field_gets_enctype(self):
        with self.app.test_request_context():
            html = self.render(EditProfileForm('john'))
        self.assertTrue(html.startswith(
            '\n<form action="" method="post" '
            'enctype="multipart/form-data">'))

    def test_enctype_goes_before_id_and_novalidate(self):
        with self.app.test_request_context():
            template = self.app.jinja_env.get_template('bootstrap_wtf.html')
            html = str(template.module.quick_form(
                EditProfileForm('john'), id='profile', novalidate=True))
        self.assertTrue(html.startswith(
            '\n<form action="" method="post" '
            'enctype="multipart/form-data" id="profile" novalidate>'))


if __name__ == '__main__':
    unittest.main(verbosity=2)

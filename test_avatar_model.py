#!/usr/bin/env python
from calendar import timegm
from datetime import datetime, timedelta
from hashlib import md5
from io import BytesIO
import os
import shutil
import tempfile
import unittest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_migrate import downgrade, upgrade
from PIL import Image
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from app import create_app, db
from app.avatars import (AVATAR_MAX_BYTES, AVATAR_SIZE, MSG_BAD_IMAGE,
                         MSG_TOO_LARGE, AvatarError, process_avatar)
from app.models import User, naive_utcnow
from config import Config

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'migrations')
AVATARS_REVISION = 'c4e8a1d3f5b7'
PARENT_REVISION = 'b7d2f4a8c6e1'

RED = (255, 0, 0)
BLUE = (0, 0, 255)


class AvatarTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'


def encode(image, fmt, **params):
    out = BytesIO()
    image.save(out, fmt, **params)
    return out.getvalue()


def split_image(size, vertical=True):
    """First half red, second half blue: left/right, or top/bottom."""
    width, height = size
    image = Image.new('RGB', size, RED)
    box = (width // 2, 0, width, height) if vertical \
        else (0, height // 2, width, height)
    image.paste(Image.new('RGB', (box[2] - box[0], box[3] - box[1]), BLUE),
                box[:2])
    return image


def noise_png(side=64):
    return encode(Image.frombytes('RGB', (side, side),
                                  os.urandom(side * side * 3)), 'PNG')


def pad_to(data, size):
    # Decoders stop at the end of the image, so trailing bytes are harmless.
    return data + b'\0' * (size - len(data))


def decode(png):
    image = Image.open(BytesIO(png))
    image.load()
    return image


def close(pixel, expected, tolerance=40):
    return all(abs(a - b) <= tolerance for a, b in zip(pixel, expected))


class ProcessAvatarCase(unittest.TestCase):
    def assertColour(self, image, xy, expected):
        pixel = image.convert('RGB').getpixel(xy)
        self.assertTrue(close(pixel, expected),
                        f'pixel {xy} is {pixel}, expected near {expected}')

    def test_png_comes_out_as_256_square_png(self):
        out = decode(process_avatar(encode(split_image((300, 300)), 'PNG')))
        self.assertEqual(out.format, 'PNG')
        self.assertEqual(out.size, (AVATAR_SIZE, AVATAR_SIZE))
        self.assertEqual(AVATAR_SIZE, 256)

    def test_jpeg_comes_out_as_256_square_png(self):
        out = decode(process_avatar(encode(split_image((300, 300)), 'JPEG')))
        self.assertEqual(out.format, 'PNG')
        self.assertEqual(out.size, (256, 256))
        self.assertColour(out, (10, 128), RED)
        self.assertColour(out, (245, 128), BLUE)

    def test_small_image_is_scaled_up(self):
        out = decode(process_avatar(encode(split_image((32, 32)), 'PNG')))
        self.assertEqual(out.size, (256, 256))

    def test_wide_image_is_cropped_around_the_centre(self):
        # 400x200: the middle 200x200 holds half of each colour.
        out = decode(process_avatar(encode(split_image((400, 200)), 'PNG')))
        self.assertEqual(out.size, (256, 256))
        self.assertColour(out, (10, 128), RED)
        self.assertColour(out, (245, 128), BLUE)

    def test_tall_jpeg_is_cropped_around_the_centre(self):
        out = decode(process_avatar(encode(
            split_image((200, 400), vertical=False), 'JPEG')))
        self.assertEqual(out.size, (256, 256))
        self.assertColour(out, (128, 10), RED)
        self.assertColour(out, (128, 245), BLUE)

    def test_exif_orientation_is_applied(self):
        # Stored 200x100 with the red half on the left. Orientation 6 means
        # "rotate 90 degrees clockwise to view", so it displays red on top.
        exif = Image.Exif()
        exif[0x0112] = 6
        raw = encode(split_image((200, 100)), 'JPEG', exif=exif)
        out = decode(process_avatar(raw))
        self.assertEqual(out.size, (256, 256))
        self.assertColour(out, (128, 10), RED)
        self.assertColour(out, (128, 245), BLUE)

    def test_metadata_is_stripped(self):
        exif = Image.Exif()
        exif[0x010E] = 'private caption'
        raw = encode(split_image((100, 100)), 'JPEG', exif=exif)
        png = process_avatar(raw)
        self.assertNotIn(b'private caption', png)
        self.assertNotIn(b'eXIf', png)
        self.assertNotIn('exif', decode(png).info)

    def test_transparency_is_kept(self):
        image = Image.new('RGBA', (64, 64), (255, 0, 0, 0))
        out = decode(process_avatar(encode(image, 'PNG')))
        self.assertEqual(out.mode, 'RGBA')
        self.assertEqual(out.getpixel((0, 0))[3], 0)

    def test_palette_png_is_accepted(self):
        image = split_image((64, 64)).convert('P')
        out = decode(process_avatar(encode(image, 'PNG')))
        self.assertEqual(out.size, (256, 256))
        self.assertColour(out, (10, 128), RED)

    def test_gif_is_rejected(self):
        raw = encode(split_image((64, 64)).convert('P'), 'GIF')
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(raw)
        self.assertEqual(ctx.exception.message, 'Please upload a PNG or JPEG '
                                                'image.')

    def test_text_file_is_rejected(self):
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(b'This is not a picture, whatever its name says.')
        self.assertEqual(ctx.exception.message, MSG_BAD_IMAGE)

    def test_empty_upload_is_rejected(self):
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(b'')
        self.assertEqual(ctx.exception.message, MSG_BAD_IMAGE)

    def test_truncated_png_is_rejected(self):
        raw = noise_png()
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(raw[:len(raw) * 6 // 10])
        self.assertEqual(ctx.exception.message, MSG_BAD_IMAGE)

    def test_truncated_jpeg_is_rejected(self):
        raw = encode(Image.frombytes('RGB', (64, 64), os.urandom(64 * 64 * 3)),
                     'JPEG')
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(raw[:len(raw) // 2])
        self.assertEqual(ctx.exception.message, MSG_BAD_IMAGE)

    def test_over_25_megapixels_is_rejected(self):
        raw = encode(Image.new('L', (6000, 5000)), 'PNG')
        self.assertLess(len(raw), AVATAR_MAX_BYTES)
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(raw)
        self.assertEqual(ctx.exception.message, MSG_BAD_IMAGE)

    def test_exactly_2_mb_is_accepted(self):
        raw = pad_to(noise_png(), AVATAR_MAX_BYTES)
        self.assertEqual(len(raw), 2 * 1024 * 1024)
        out = decode(process_avatar(raw))
        self.assertEqual(out.size, (256, 256))

    def test_2_mb_plus_one_byte_is_rejected(self):
        raw = pad_to(noise_png(), AVATAR_MAX_BYTES + 1)
        with self.assertRaises(AvatarError) as ctx:
            process_avatar(raw)
        self.assertEqual(ctx.exception.message,
                         'The picture must be 2 MB or smaller.')
        self.assertEqual(ctx.exception.message, MSG_TOO_LARGE)

    def test_error_message_is_the_exception_text(self):
        self.assertEqual(str(AvatarError('nope')), 'nope')
        self.assertEqual(AvatarError('nope').message, 'nope')


class AvatarModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(AvatarTestConfig)
        if 'main.avatar_image' not in self.app.view_functions:
            # The real endpoint is built elsewhere; the model only needs
            # something url_for can resolve.
            self.app.add_url_rule('/avatar/<int:id>',
                                  endpoint='main.avatar_image',
                                  view_func=lambda id: '')
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username='john'):
        u = User(username=username, email=username + '@example.com')
        db.session.add(u)
        db.session.commit()
        return u

    def request(self):
        return self.app.test_request_context()

    def test_columns_are_nullable_and_postgres_typed(self):
        columns = User.__table__.c
        self.assertTrue(columns.avatar_data.nullable)
        self.assertTrue(columns.avatar_updated_at.nullable)
        self.assertEqual(
            columns.avatar_data.type.compile(dialect=postgresql.dialect()),
            'BYTEA')
        self.assertEqual(
            columns.avatar_updated_at.type.compile(
                dialect=postgresql.dialect()),
            'TIMESTAMP WITHOUT TIME ZONE')

    def test_new_user_has_no_avatar(self):
        u = self.add_user()
        self.assertFalse(u.has_avatar)
        self.assertIsNone(u.avatar_data)
        self.assertIsNone(u.avatar_updated_at)

    def test_avatar_without_upload_is_the_gravatar_url(self):
        u = User(username='john', email='john@example.com')
        self.assertEqual(u.avatar(128), ('https://www.gravatar.com/avatar/'
                                         'd4c74594d841139328695756648b6bd6'
                                         '?d=identicon&s=128'))
        digest = md5(b'john@example.com').hexdigest()
        self.assertEqual(
            u.avatar(64, _external=True),
            f'https://www.gravatar.com/avatar/{digest}?d=identicon&s=64')

    def test_avatar_with_upload_points_at_the_image_endpoint(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        db.session.commit()
        with self.request():
            url = u.avatar(128)
        self.assertIn(f'/avatar/{u.id}', url)
        self.assertIn('s=128', url)
        self.assertIn('v=', url)
        self.assertNotIn('gravatar', url)
        self.assertFalse(url.startswith('http'))

    def test_external_avatar_is_absolute(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        db.session.commit()
        with self.request():
            url = u.avatar(64, _external=True)
        self.assertTrue(url.startswith('http://'))
        self.assertIn(f'/avatar/{u.id}', url)
        self.assertIn('s=64', url)

    def test_version_is_the_utc_timestamp_of_the_upload(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        u.avatar_updated_at = datetime(2026, 1, 2, 3, 4, 5)
        db.session.commit()
        expected = timegm((2026, 1, 2, 3, 4, 5))
        with self.request():
            self.assertIn(f'v={expected}', u.avatar(128))
            u.avatar_updated_at += timedelta(seconds=7)
            self.assertIn(f'v={expected + 7}', u.avatar(128))

    def test_set_avatar_stores_both_columns_in_naive_utc(self):
        u = self.add_user()
        before = naive_utcnow()
        u.set_avatar(b'png-bytes')
        after = naive_utcnow()
        self.assertTrue(u.has_avatar)
        self.assertEqual(u.avatar_data, b'png-bytes')
        self.assertIsNone(u.avatar_updated_at.tzinfo)
        self.assertTrue(before <= u.avatar_updated_at <= after)

    def test_set_avatar_does_not_commit(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        db.session.rollback()
        self.assertFalse(u.has_avatar)
        self.assertIsNone(u.avatar_data)

    def test_clear_avatar_resets_both_columns_without_committing(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        db.session.commit()
        u.clear_avatar()
        self.assertFalse(u.has_avatar)
        self.assertIsNone(u.avatar_data)
        self.assertIsNone(u.avatar_updated_at)
        db.session.rollback()
        self.assertTrue(u.has_avatar)
        self.assertEqual(u.avatar_data, b'png-bytes')

    def test_cleared_avatar_goes_back_to_the_gravatar_url(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        db.session.commit()
        u.clear_avatar()
        db.session.commit()
        self.assertTrue(u.avatar(128).startswith('https://www.gravatar.com/'))

    def test_avatar_survives_a_round_trip(self):
        u = self.add_user()
        png = process_avatar(encode(split_image((100, 100)), 'PNG'))
        u.set_avatar(png)
        db.session.commit()
        user_id = u.id
        db.session.expunge_all()
        loaded = db.session.get(User, user_id)
        self.assertTrue(loaded.has_avatar)
        self.assertEqual(loaded.avatar_data, png)

    def test_loading_a_user_does_not_load_avatar_data(self):
        u = self.add_user()
        u.set_avatar(b'x' * 1000)
        db.session.commit()
        user_id = u.id
        db.session.expunge_all()
        loaded = db.session.get(User, user_id)
        self.assertNotIn('avatar_data', sa.inspect(loaded).dict)
        self.assertIn('avatar_data', sa.inspect(loaded).unloaded)
        self.assertIn('avatar_updated_at', sa.inspect(loaded).dict)
        self.assertTrue(loaded.has_avatar)
        self.assertNotIn('avatar_data', sa.inspect(loaded).dict)
        self.assertEqual(loaded.avatar_data, b'x' * 1000)

    def test_to_dict_keeps_its_keys_and_links_the_gravatar(self):
        u = self.add_user()
        with self.request():
            data = u.to_dict()
        self.assertEqual(
            set(data), {'id', 'username', 'last_seen', 'about_me',
                        'post_count', 'follower_count', 'following_count',
                        '_links'})
        self.assertEqual(set(data['_links']),
                         {'self', 'followers', 'following', 'avatar'})
        self.assertEqual(data['_links']['avatar'], u.avatar(128))

    def test_to_dict_links_the_uploaded_avatar_as_an_absolute_url(self):
        u = self.add_user()
        u.set_avatar(b'png-bytes')
        db.session.commit()
        with self.request():
            data = u.to_dict(include_email=True)
            expected = u.avatar(128, _external=True)
        self.assertEqual(data['_links']['avatar'], expected)
        self.assertTrue(expected.startswith('http://'))
        self.assertIn(f'/avatar/{u.id}', expected)
        self.assertIn('s=128', expected)
        self.assertEqual(data['email'], 'john@example.com')


class AvatarMigrationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.config = type('MigrationConfig', (AvatarTestConfig,), {
            'SQLALCHEMY_DATABASE_URI':
                'sqlite:///' + os.path.join(self.tmp, 'migrate.db')})
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.app_context.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def user_columns(self):
        inspector = sa.inspect(db.engine)
        return {c['name']: c for c in inspector.get_columns('user')}

    def test_there_is_a_single_head_and_it_descends_from_rsvps(self):
        cfg = AlembicConfig(os.path.join(MIGRATIONS_DIR, 'alembic.ini'))
        cfg.set_main_option('script_location', MIGRATIONS_DIR)
        script = ScriptDirectory.from_config(cfg)
        self.assertEqual(len(script.get_heads()), 1)
        self.assertEqual(script.get_revision(AVATARS_REVISION).down_revision,
                         PARENT_REVISION)

    def test_upgrade_adds_the_columns_and_downgrade_drops_them(self):
        upgrade(directory=MIGRATIONS_DIR, revision=AVATARS_REVISION)
        columns = self.user_columns()
        self.assertIn('avatar_data', columns)
        self.assertIn('avatar_updated_at', columns)
        self.assertTrue(columns['avatar_data']['nullable'])
        self.assertTrue(columns['avatar_updated_at']['nullable'])
        downgrade(directory=MIGRATIONS_DIR, revision=PARENT_REVISION)
        columns = self.user_columns()
        self.assertNotIn('avatar_data', columns)
        self.assertNotIn('avatar_updated_at', columns)
        self.assertIn('about_me', columns)

    def test_upgrade_keeps_existing_users(self):
        upgrade(directory=MIGRATIONS_DIR, revision=PARENT_REVISION)
        with db.engine.begin() as conn:
            conn.execute(sa.text(
                'INSERT INTO "user" (username, email) '
                "VALUES ('john', 'john@example.com')"))
        upgrade(directory=MIGRATIONS_DIR, revision=AVATARS_REVISION)
        with db.engine.connect() as conn:
            row = conn.execute(sa.text(
                'SELECT username, avatar_data, avatar_updated_at '
                'FROM "user"')).one()
        self.assertEqual(tuple(row), ('john', None, None))


if __name__ == '__main__':
    unittest.main(verbosity=2)

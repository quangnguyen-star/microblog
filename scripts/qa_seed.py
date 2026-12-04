"""Create the data QA scenarios start from and print one JSON object of ids.

Usage: python qa_seed.py <qa-run-id> <qa-login-email>

Run it from the app's root with the app's own environment (SECRET_KEY,
DATABASE_URL). Only the JSON object goes to stdout; everything else goes to
stderr. It may run more than once per run: every call makes new users, named
after the run plus a per-call nonce, and never assumes an empty database.

Each call creates three users through the app's own models, with a password
hash no password can match: an organizer and an attendee who each have posts,
and a quiet user who has none. It also makes sure the signed-in QA user from
QA_LOGIN_EMAIL exists. The QA user is the same one scripts/qa_mint.py signs in,
and gets the same about_me, so the order the two hooks run in does not matter.

The organizer has an upcoming event and a past one, and the QA user has two
upcoming events of its own. The Events page lists upcoming events soonest
first and shows Delete only on the signed-in user's own, so each call places
its three upcoming events, in the order own, own later, organizer's, ahead of
every upcoming event already in the database. The QA user's newest first event
is then the first Delete button on the page, and all three are on the first
page, even when the seed has already run in this database.
"""
import contextlib
import json
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone

UNUSABLE_HASH = '!'
QA_EMAIL = re.compile(r'qa\+[^@\s]+@[^@\s]+', re.IGNORECASE)


def slug(text, limit):
    return re.sub(r'[^A-Za-z0-9_-]+', '-', text)[:limit]


def main(args):
    run_id = args[0].strip() if args else ''
    login_email = args[1] if len(args) > 1 else ''
    if not run_id:
        sys.exit('qa_seed: the QA run id is required')
    if not QA_EMAIL.fullmatch(login_email):
        sys.exit('qa_seed: QA_LOGIN_EMAIL must be a qa+* address')

    sys.path.insert(0, os.getcwd())
    import sqlalchemy as sa
    from flask_migrate import upgrade
    from app import create_app, db
    from app.models import Event, Post, User

    run = slug(run_id, 30)
    nonce = secrets.token_hex(3)
    domain = login_email.rsplit('@', 1)[1]
    tag = f'QA RUN {run}'

    def new_user(role):
        # The nonce comes first so no seeded username contains the QA user's,
        # which is qa- plus the run-like part of QA_LOGIN_EMAIL.
        name = f'qa-{nonce}-{role}-{run}'
        user = User(username=name, email=f'qa+{run}-{nonce}-{role}@{domain}',
                    password_hash=UNUSABLE_HASH, about_me=f'{tag} {role}')
        db.session.add(user)
        return user

    def new_post(user, label):
        post = Post(body=f'{tag} {nonce} {label}', author=user)
        db.session.add(post)
        return post

    def new_event(user, label, starts_at):
        event = Event(title=f'{tag} {nonce} {label} event',
                      starts_at=starts_at,
                      location=f'{tag} {nonce} {label} venue',
                      description=f'{tag} {nonce} {label} details',
                      author=user)
        db.session.add(event)
        return event

    app = create_app()
    with app.app_context():
        # A fresh QA database has no tables yet. Alembic's progress must not
        # reach stdout, which carries only the JSON object.
        with contextlib.redirect_stdout(sys.stderr):
            upgrade()

        login_user = db.session.scalar(
            sa.select(User).where(User.email == login_email))
        if login_user is None:
            login_user = User(
                username=slug(login_email.split('@', 1)[0], 64),
                email=login_email, password_hash=UNUSABLE_HASH)
            db.session.add(login_user)
        login_user.about_me = login_email

        # The app compares event times with naive UTC now. Events go one step
        # apart, ending a step before the soonest upcoming event there is (or
        # a fortnight out). A step is an hour, or less if that leaves no room.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        horizon = now + timedelta(days=14)
        soonest = db.session.scalar(
            sa.select(sa.func.min(Event.starts_at)).where(
                Event.starts_at > now))
        base = min(soonest or horizon, horizon)
        step = min(timedelta(hours=1), (base - now) / 4)

        organizer = new_user('organizer')
        attendee = new_user('attendee')
        quiet = new_user('quiet')
        organizer_post = new_post(organizer, 'organizer first post')
        new_post(organizer, 'organizer second post')
        attendee_post = new_post(attendee, 'attendee first post')
        own_event = new_event(login_user, 'own-first', base - step * 3)
        own_later_event = new_event(login_user, 'own-later', base - step * 2)
        upcoming_event = new_event(organizer, 'other-upcoming', base - step)
        past_event = new_event(organizer, 'other-past',
                               now - timedelta(days=7))
        db.session.commit()

        out = {
            'organizer_id': organizer.id,
            'organizer_username': organizer.username,
            'organizer_email': organizer.email,
            'organizer_post_id': organizer_post.id,
            'attendee_id': attendee.id,
            'attendee_username': attendee.username,
            'attendee_email': attendee.email,
            'attendee_post_id': attendee_post.id,
            'quiet_id': quiet.id,
            'quiet_username': quiet.username,
            'quiet_email': quiet.email,
            'login_user_id': login_user.id,
            'login_username': login_user.username,
            'event_id': upcoming_event.id,
            'event_title': upcoming_event.title,
            'event_location': upcoming_event.location,
            'event_description': upcoming_event.description,
            'event_author': organizer.username,
            'past_event_title': past_event.title,
            'own_event_title': own_event.title,
            'own_later_event_title': own_later_event.title,
            'own_later_event_id': own_later_event.id,
        }
        sys.stdout.write(json.dumps(out) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])

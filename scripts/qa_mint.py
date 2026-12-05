"""Mint a signed-in QA session and print its cookie value on stdout.

Usage: python qa_mint.py <qa-login-email> [role]

Run it from the app's root with the app's own environment (SECRET_KEY,
DATABASE_URL), so the cookie is signed with the key the running app checks.
Only the cookie value goes to stdout; everything else goes to stderr.

The user is found or created through the app's own models and signed in
through Flask-Login, so the cookie is what the login form would have set. Its
password hash is one no password can match. The role argument matters for one
role only: "moderator" makes the user a moderator by running the operator's own
command, flask set-moderator <username>, so a moderator session is what that
command produces. Any other role is accepted and ignored.

The user's about_me is set to its email: GET /edit_profile renders that text
for the signed-in user only, which is what fleet.conf's QA_SESSION_CHECK reads.
"""
import contextlib
import os
import re
import sys

UNUSABLE_HASH = '!'


def username_for(email):
    local_part = email.split('@', 1)[0]
    return re.sub(r'[^A-Za-z0-9_-]+', '-', local_part)[:64]


def make_moderator(app, user):
    runner = app.test_cli_runner()
    result = runner.invoke(args=['set-moderator', user.username])
    if result.exit_code != 0:
        sys.exit('qa_mint: flask set-moderator failed: '
                 + result.output.strip())


def main(args):
    email = args[0] if args else ''
    role = args[1] if len(args) > 1 else ''
    if not re.fullmatch(r'qa\+[^@\s]+@[^@\s]+', email, re.IGNORECASE):
        sys.exit('qa_mint: the email must be a qa+* address')

    sys.path.insert(0, os.getcwd())
    import sqlalchemy as sa
    from flask import session
    from flask_login import login_user
    from flask_migrate import upgrade
    from app import create_app, db
    from app.models import User

    app = create_app()
    with app.app_context():
        # A fresh QA database has no tables yet. Alembic's progress must not
        # reach stdout, which carries only the cookie value.
        with contextlib.redirect_stdout(sys.stderr):
            upgrade()

        user = db.session.scalar(sa.select(User).where(User.email == email))
        if user is None:
            user = User(username=username_for(email), email=email,
                        password_hash=UNUSABLE_HASH)
            db.session.add(user)
        user.about_me = email
        db.session.commit()
        if role == 'moderator':
            make_moderator(app, user)

        with app.test_request_context():
            login_user(user)
            data = dict(session)
        # _id fingerprints the browser that signed in, which this process is
        # not. Without it Flask-Login only marks the session as not fresh.
        data.pop('_id', None)
        serializer = app.session_interface.get_signing_serializer(app)
        sys.stdout.write(serializer.dumps(data) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])

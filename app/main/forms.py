from datetime import datetime, timezone
from flask import request
from flask_wtf import FlaskForm
from flask_wtf.file import FileField
from wtforms import BooleanField, SelectField, StringField, SubmitField, \
    TextAreaField, DateTimeLocalField
from wtforms.validators import ValidationError, DataRequired, InputRequired, \
    Length, Optional
import sqlalchemy as sa
from flask_babel import _, lazy_gettext as _l
from app import db
from app.avatars import AvatarError, process_avatar
from app.models import REPORT_REASONS, User


class EditProfileForm(FlaskForm):
    username = StringField(_l('Username'), validators=[DataRequired()])
    about_me = TextAreaField(_l('About me'),
                             validators=[Length(min=0, max=140)])
    avatar = FileField(_l('Profile picture'))
    submit = SubmitField(_l('Submit'))

    def __init__(self, original_username, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_username = original_username
        # The stored PNG for a valid upload, set by validate_avatar.
        self.avatar_png = None

    def validate_username(self, username):
        if username.data != self.original_username:
            user = db.session.scalar(sa.select(User).where(
                User.username == username.data))
            if user is not None:
                raise ValidationError(_('Please use a different username.'))

    def validate_avatar(self, avatar):
        if not avatar.data:
            return
        try:
            self.avatar_png = process_avatar(avatar.data.read())
        except AvatarError as error:
            raise ValidationError(error.message)


class EmptyForm(FlaskForm):
    submit = SubmitField('Submit')


class PostForm(FlaskForm):
    post = TextAreaField(_l('Say something'), validators=[
        DataRequired(), Length(min=1, max=140)])
    submit = SubmitField(_l('Submit'))


class SearchForm(FlaskForm):
    q = StringField(_l('Search'), validators=[DataRequired()])

    def __init__(self, *args, **kwargs):
        if 'formdata' not in kwargs:
            kwargs['formdata'] = request.args
        if 'meta' not in kwargs:
            kwargs['meta'] = {'csrf': False}
        super(SearchForm, self).__init__(*args, **kwargs)


class PostSearchForm(FlaskForm):
    """The search page's filters, read from the query string so a result
    URL can be shared. Field names are the query parameters; the ids are
    prefixed so they never collide with the top-bar box (id ``q``). Nothing
    is validated here: parse_search_args owns the rules and the messages."""
    q = StringField(_l('Keywords'), id='search-q')
    author = StringField(_l('Author username'), id='search-author')
    to = StringField(_l('To date'), id='search-to')
    followed = BooleanField(_l('Only people I follow'), id='search-followed',
                            render_kw={'value': '1'})

    def __init__(self, *args, **kwargs):
        if 'formdata' not in kwargs:
            kwargs['formdata'] = request.args
        if 'meta' not in kwargs:
            kwargs['meta'] = {'csrf': False}
        super().__init__(*args, **kwargs)
        # Only followed=1 turns the filter on, as in the search core.
        self.followed.data = (self.followed.raw_data or [''])[0] == '1'


# "from" is a keyword, so this field cannot be declared in the class body.
setattr(PostSearchForm, 'from', StringField(_l('From date'), id='search-from'))


class MessageForm(FlaskForm):
    message = TextAreaField(_l('Message'), validators=[
        DataRequired(), Length(min=1, max=140)])
    submit = SubmitField(_l('Submit'))


class EventForm(FlaskForm):
    title = StringField(_l('Title'), validators=[
        DataRequired(message=_l('Please enter a title.')),
        Length(max=120,
               message=_l('Title must be at most %(max)d characters.'))])
    starts_at = DateTimeLocalField(
        _l('Date and time (UTC)'), format='%Y-%m-%dT%H:%M',
        validators=[InputRequired(
            message=_l('Please choose a date and time.'))])
    location = StringField(_l('Location'), validators=[
        DataRequired(message=_l('Please enter a location.')),
        Length(max=200,
               message=_l('Location must be at most %(max)d characters.'))])
    description = TextAreaField(_l('Description'), validators=[
        Optional(),
        Length(max=500,
               message=_l('Description must be at most %(max)d characters.'))])
    submit = SubmitField(_l('Create event'))

    def validate_starts_at(self, starts_at):
        if starts_at.data is None:
            return
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if starts_at.data <= now:
            raise ValidationError(
                _('Please choose a date and time in the future.'))


REPORT_REASON_LABELS = {
    'spam': _l('Spam'),
    'harassment': _l('Harassment'),
    'other': _l('Other'),
}


class ReportForm(FlaskForm):
    reason = SelectField(
        _l('Reason'), validators=[DataRequired()],
        choices=[(reason, REPORT_REASON_LABELS[reason])
                 for reason in REPORT_REASONS])
    note = TextAreaField(_l('Note (optional)'), validators=[
        Optional(),
        Length(max=300,
               message=_l('Note must be at most %(max)d characters.'))])
    submit = SubmitField(_l('Report post'))

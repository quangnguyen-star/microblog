from datetime import datetime, timezone
from flask import request
from flask_wtf import FlaskForm
from wtforms import StringField, SubmitField, TextAreaField, \
    DateTimeLocalField
from wtforms.validators import ValidationError, DataRequired, InputRequired, \
    Length, Optional
import sqlalchemy as sa
from flask_babel import _, lazy_gettext as _l
from app import db
from app.models import User


class EditProfileForm(FlaskForm):
    username = StringField(_l('Username'), validators=[DataRequired()])
    about_me = TextAreaField(_l('About me'),
                             validators=[Length(min=0, max=140)])
    submit = SubmitField(_l('Submit'))

    def __init__(self, original_username, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_username = original_username

    def validate_username(self, username):
        if username.data != self.original_username:
            user = db.session.scalar(sa.select(User).where(
                User.username == username.data))
            if user is not None:
                raise ValidationError(_('Please use a different username.'))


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

# Python 3.11: every pin in requirements.txt (psycopg2-binary, greenlet, multidict, MarkupSafe) ships a
# wheel for it. The slim image has no compiler or pg_config, so a newer Python fails at pip install.
FROM python:3.11-slim

COPY requirements.txt requirements.txt
RUN pip install -r requirements.txt
RUN pip install gunicorn pymysql cryptography

COPY app app
COPY migrations migrations
COPY microblog.py config.py boot.sh ./
RUN chmod a+x boot.sh

ENV FLASK_APP microblog.py
RUN flask translate compile

EXPOSE 5000
ENTRYPOINT ["./boot.sh"]

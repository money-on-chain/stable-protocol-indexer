FROM python:3.12-slim

LABEL maintainer='martin.mulone@moneyonchain.com'

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir /home/www-data && mkdir /home/www-data/app

ARG CONFIG=config.json

WORKDIR /home/www-data/app/
COPY app_run_indexer.py ./
ADD $CONFIG ./config.json
COPY indexer/ ./indexer/
COPY scripts/ ./scripts/

ENV PATH="$PATH:/home/www-data/app/"
ENV AWS_DEFAULT_REGION=us-west-1

ENV PYTHONPATH="/home/www-data/app/"

CMD [ "python", "./app_run_indexer.py" ]

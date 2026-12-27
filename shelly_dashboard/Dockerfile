FROM python:3.12-alpine

COPY shelly_dashboard.py /app/shelly_dashboard.py
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
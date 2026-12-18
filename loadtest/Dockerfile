FROM locustio/locust:2.48.0
WORKDIR /home/locust
COPY locust.conf locustfile.py profile_schema.py profile.json ./
ENTRYPOINT ["locust", "--config", "/home/locust/locust.conf", "-f", "/home/locust/locustfile.py"]

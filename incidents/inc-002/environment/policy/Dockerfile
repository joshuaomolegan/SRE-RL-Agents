FROM python:3.12.16-slim-trixie
WORKDIR /app
COPY server.py .
USER 10001
EXPOSE 8443
ENTRYPOINT ["python", "/app/server.py"]

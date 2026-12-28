FROM python:3.12.16-slim-trixie
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY storefront/ storefront/
USER 10001
EXPOSE 8080

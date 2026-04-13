FROM python:3.12-slim
WORKDIR /app
COPY app.py /app/app.py
COPY interactions.py /app/interactions.py
COPY static /app/static
EXPOSE 8080
CMD ["python3", "/app/app.py"]

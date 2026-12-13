# Python 3.11: kafka-python 2.0.2 does not run on 3.12
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY simulator.py .
CMD ["python", "-u", "simulator.py"]

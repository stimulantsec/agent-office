# UBI Python image: runs fine under OKD's random non-root UID.
FROM registry.access.redhat.com/ubi9/python-312:latest

WORKDIR /opt/app-root/src
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .

ENV OFFICE_HOST=0.0.0.0 \
    OFFICE_PORT=8765 \
    OFFICE_DB=/data/office.db \
    PYTHONUNBUFFERED=1
EXPOSE 8765
CMD ["python", "server.py"]

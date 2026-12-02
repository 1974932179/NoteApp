FROM python:3.11-slim

WORKDIR /app

# iputils-ping so the admin "test the server" tool can actually ping a host.
RUN apt-get update && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . /app

RUN groupadd --system notesapp \
    && useradd --system --gid notesapp --no-create-home notesapp \
    && install -d -m 0750 -o notesapp -g notesapp /var/log/notesapp /app/backups \
    && install -m 0640 -o notesapp -g notesapp /dev/null /var/log/notesapp/app.log

USER notesapp

EXPOSE 5000

CMD ["python", "app.py"]

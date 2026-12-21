FROM python:3.12-slim

WORKDIR /tests
RUN mkdir -p /tests /logs/verifier /work /var/lib/crux_authoritative
COPY test.sh /tests/test.sh
COPY test_outputs.py /tests/test_outputs.py
RUN chmod 0755 /tests/test.sh /tests/test_outputs.py

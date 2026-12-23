-- Dev only. The table svipul/skogul fills in production; here extras/tools/fake-snmp.py does.
CREATE TABLE snmp (time timestamp NOT NULL, metadata jsonb NOT NULL, data jsonb NOT NULL);

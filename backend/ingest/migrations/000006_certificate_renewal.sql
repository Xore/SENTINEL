-- Collector certificate renewal (#34, ADR 0014).
--
-- A collector renews over mTLS with its current, unexpired certificate; the
-- hub issues a new one for a fresh key and swaps certificate_serial in the
-- same transaction. The serial it replaced is kept here so a renewal whose
-- response was lost can be retried with the old certificate. Only renewal
-- consults this column: ingest authorization accepts certificate_serial alone.

ALTER TABLE collectors
    ADD COLUMN previous_certificate_serial TEXT UNIQUE;

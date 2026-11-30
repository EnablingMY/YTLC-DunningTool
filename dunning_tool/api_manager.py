# -*- coding: utf-8 -*-
"""
api_manager.py - HTTP job triggering via requests.

Endpoint: POST {base_url}/jobservermgr/api/triggerJob
          ?jobName=<name>&jobGroup=Collection&params=<params>

Receives `log` and `tr` callables so messages are localised.
"""

import http.client
import time
from urllib.parse import urlsplit

import requests


class APIError(Exception):
    """Raised when the trigger API cannot be reached or returns an error."""


class _RawResponse:
    """Minimal requests-like response wrapper for raw http.client calls."""

    def __init__(self, status, text):
        self.status_code = status
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise APIError("HTTP %d: %s" % (self.status_code,
                                            self.text[:200]))


class APIManager:
    PATH = "/jobservermgr/api/triggerJob"

    # jobservermgr groups seen in the wild:
    #   Collection  - dunning DebitAction jobs (default)
    #   _jobserver_ - platform sync jobs (SKG blacklist sync)
    DEFAULT_GROUP = "Collection"
    SKG_JOBSERVER_GROUP = "_jobserver_"
    SKG_BLACKLIST_SYNC_JOB = "SKGBlacklistSyncJob"

    def __init__(self, api_config, log=None, tr=None):
        self._cfg = api_config
        self._log = log or (lambda msg: None)
        self._tr = tr or (lambda text, **kw: text)

    def _t(self, key, **kwargs):
        self._log(self._tr(key, **kwargs))

    # ------------------------------------------------------------------
    def _build_url(self, job_name, params, job_group):
        base = str(self._cfg["base_url"]).rstrip("/")
        return "%s%s?jobName=%s&jobGroup=%s&params=%s" % (
            base, self.PATH, job_name, job_group, params)

    def _post_raw(self, url, raw_target):
        """POST with the request target sent VERBATIM (no re-encoding).

        requests encodes '|' as %7C in the query string; the jobservermgr
        API expects the raw curl-style target (params=QRY_DATE=...|...),
        and the encoded form was reported to truncate the QRY_DATE value.
        http.client writes the target byte-for-byte, matching the
        requirement curl exactly.
        """
        parts = urlsplit(url)
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(
                parts.hostname, parts.port or 443,
                timeout=int(self._cfg.get("timeout", 30)))
        else:
            conn = http.client.HTTPConnection(
                parts.hostname, parts.port or 80,
                timeout=int(self._cfg.get("timeout", 30)))
        try:
            conn.request("POST", raw_target,
                         headers={"Accept": "*/*", "Connection": "close"})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            return _RawResponse(resp.status, body)
        finally:
            conn.close()

    def _post_with_retry(self, url, raw_target=None):
        """POST once per configured retry; returns the last response.

        raw_target: when given, the request line is sent verbatim via
        http.client (curl semantics) instead of through requests.
        """
        timeout = int(self._cfg.get("timeout", 30))
        retries = int(self._cfg.get("retries", 3))

        last_exc = None
        for attempt in range(1, retries + 1):
            self._t("Triggering API: {url}", url=url)
            try:
                if raw_target is not None:
                    resp = self._post_raw(url, raw_target)
                else:
                    resp = requests.post(url, timeout=timeout)
                self._t("API response status: {code}, body: {body}",
                        code=resp.status_code, body=resp.text)
                resp.raise_for_status()
                return resp
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(2)
        self._t("API call failed: {error}", error=last_exc)
        raise APIError("API call failed after %d attempts: %s"
                       % (retries, last_exc))

    def trigger_job(self, job_name, params):
        """Trigger a job on the default Collection group."""
        return self._post_with_retry(
            self._build_url(job_name, params, self.DEFAULT_GROUP))

    def trigger_skg_blacklist_sync_job(self, qry_date):
        """SKGBlacklistSyncJob on the _jobserver_ group (TAB3).

        qry_date: 'YYYY-MM-DD' string (validated/formatted by the caller).

        Wire format: the server-side CliTriggerController tokenizes the
        params value on '|' AND '-' (StringTokenizer style), so a
        hyphenated date silently truncates to its year
        (QRY_DATE=2026-10-21 -> QRY_DATE=2026; only the first fragment
        survives for _jobserver_ stateful jobs and is even persisted
        back into CC.POLL_JOB_DETAILS.JOB_DATA). The business class
        parses the compact form fine (string2SQLDate, verified
        end-to-end 2026-10-22: a SCAN_STATE='B' row was scanned+notified
        with QRY_DATE=20261021|REPROCESS=Y|SP_ID=101), so the hyphens
        are stripped here before sending.
        """
        params = "QRY_DATE=%s|REPROCESS=Y|SP_ID=101" % qry_date.replace("-", "")
        raw_target = "%s?jobName=%s&jobGroup=%s&params=%s" % (
            self.PATH, self.SKG_BLACKLIST_SYNC_JOB,
            self.SKG_JOBSERVER_GROUP, params)
        base = str(self._cfg["base_url"]).rstrip("/")
        return self._post_with_retry(base + raw_target,
                                     raw_target=raw_target)

    # ------------------------------------------------------------------
    def trigger_debit_action_job(self):
        """DebitActionJob - generates overdue instances / rule actions."""
        return self.trigger_job("DebitActionJob", "DEBIT_GROUP_TYPE=B|SP_ID=101")

    def trigger_debit_action_deal_job(self):
        """DebitActionDealJob - executes pending debit actions."""
        return self.trigger_job("DebitActionDealJob", "DEBIT_ACTION_DEAL,SP_ID=101")

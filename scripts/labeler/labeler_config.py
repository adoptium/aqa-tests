"""
Offline evaluation of ``.github/labeler.yml`` (fuxingloh/multi-labeler, config ``version: v1``).

The GitHub Action evaluates the ``title``, ``body`` and ``comment`` matchers with JavaScript's
``new RegExp(regex).test(text)``. This module mirrors that behaviour in Python so the same
configuration can be unit tested and dry-run against existing issues before it is enabled.

Only the matcher keys that apply to issues are supported (``title``, ``body``, ``comment``).
Patterns must use syntax shared by Python ``re`` and JavaScript ``RegExp``; ``validate_pattern``
rejects Python-only constructs (inline flags, ``(?P<name>``, ``\\A``, ``\\Z``, ...).
"""

import re
from dataclasses import dataclass

import yaml

SUPPORTED_MATCHERS = ('title', 'body', 'comment')

# Valid for the multi-labeler Action but not evaluated here (PR-only or file based matchers).
UNSUPPORTED_MATCHERS = ('branch', 'baseBranch', 'commits', 'author', 'files')

# Constructs that behave differently, or do not exist, in JavaScript regular expressions.
_NON_PORTABLE = (
    (re.compile(r'\(\?(?:[a-zA-Z]+(?:-[a-zA-Z]*)?|-[a-zA-Z]+)[:)]'), 'inline flags such as (?i) or (?i:...)'),
    (re.compile(r'\(\?P[<=>]'), 'Python named groups (?P<name>) / (?P=name)'),
    (re.compile(r'\(\?#'), 'inline comments (?#...)'),
    (re.compile(r'\\[AZz]'), r'\A, \Z and \z anchors'),
    (re.compile(r'(?:[*+?}])\+'), 'possessive quantifiers'),
)


class ConfigError(ValueError):
    """Raised when a labeler configuration is malformed or not portable to multi-labeler."""


@dataclass(frozen=True)
class Rule:
    """One ``labels:`` entry of the configuration."""
    index: int
    label: str
    sync: bool
    matchers: dict

    @property
    def rule_id(self):
        return f'{self.label}#{self.index}'


@dataclass(frozen=True)
class Evidence:
    """A single matcher of a rule that matched the text it was evaluated against."""
    label: str
    rule_id: str
    matcher: str
    snippet: str


def validate_pattern(pattern, where='pattern'):
    """Ensure ``pattern`` compiles and only uses syntax shared with JavaScript."""
    if not isinstance(pattern, str) or not pattern:
        raise ConfigError(f'{where}: matcher regex must be a non-empty string')
    for non_portable, description in _NON_PORTABLE:
        if non_portable.search(pattern):
            raise ConfigError(f'{where}: uses {description}, which is not valid in JavaScript: {pattern}')
    try:
        return re.compile(pattern, re.ASCII)
    except re.error as e:
        raise ConfigError(f'{where}: invalid regular expression ({e}): {pattern}') from e


def parse_config(content):
    """Parse and validate the text of a ``labeler.yml`` file, returning an ordered list of rules."""
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as e:
        raise ConfigError(f'labeler config is not valid YAML: {e}') from e

    if not isinstance(data, dict):
        raise ConfigError('labeler config must be a YAML mapping')
    if data.get('version') != 'v1':
        raise ConfigError(f"labeler config 'version' must be 'v1', found {data.get('version')!r}")
    entries = data.get('labels')
    if not isinstance(entries, list) or not entries:
        raise ConfigError("labeler config requires a non-empty 'labels' list")

    rules = []
    for index, entry in enumerate(entries):
        where = f'labels[{index}]'
        if not isinstance(entry, dict) or not isinstance(entry.get('label'), str) or not entry['label']:
            raise ConfigError(f"{where}: requires a string 'label'")
        sync = entry.get('sync', False)
        if not isinstance(sync, bool):
            raise ConfigError(f"{where}: 'sync' must be a boolean")
        matcher = entry.get('matcher')
        if not isinstance(matcher, dict) or not matcher:
            raise ConfigError(f"{where} ({entry['label']}): requires a non-empty 'matcher' mapping")
        for key, pattern in matcher.items():
            if key in UNSUPPORTED_MATCHERS:
                raise ConfigError(f"{where} ({entry['label']}): matcher '{key}' applies to pull requests only")
            if key not in SUPPORTED_MATCHERS:
                raise ConfigError(f"{where} ({entry['label']}): unknown matcher '{key}'")
            validate_pattern(pattern, f"{where} ({entry['label']}) {key}")
        rules.append(Rule(index, entry['label'], sync, dict(matcher)))
    return rules


def load_config(path):
    with open(path, encoding='utf-8') as f:
        return parse_config(f.read())


def evaluate(rules, title='', body='', comment=''):
    """
    Return every matcher hit, in configuration order. A rule fires when ANY of its matchers matches,
    exactly like multi-labeler (matchers within a rule are OR-ed, results are appended and de-duplicated).
    """
    texts = {'title': title or '', 'body': body or '', 'comment': comment or ''}
    evidence = []
    for rule in rules:
        for key, pattern in rule.matchers.items():
            text = texts[key]
            if not text:
                continue
            found = re.search(pattern, text, re.ASCII)
            if found:
                evidence.append(Evidence(rule.label, rule.rule_id, key, found.group(0)))
    return evidence


def labels_for(rules, title='', body='', comment=''):
    """Unique labels, in first-match order, that the Action would add for the given text."""
    labels = []
    for hit in evaluate(rules, title, body, comment):
        if hit.label not in labels:
            labels.append(hit.label)
    return labels

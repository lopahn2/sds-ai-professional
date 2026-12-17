#!/usr/bin/env python3
"""Regenerate the checked-in Alloy log guard from the shared Python rules."""

import argparse
import json
import re
import sys
from pathlib import Path
from textwrap import indent

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "deploy/base/observability/alloy/alloy.yaml"
sys.path.insert(0, str(ROOT / "liveprobe"))
from app import redact  # noqa: E402

BEGIN = "    // BEGIN GENERATED REDACTION GUARD"
END = "    // END GENERATED REDACTION GUARD"

GUARD = r'''
// Filter physical lines before multiline framing can buffer them.
declare "guard" {
  argument "forward_to" {}

  loki.process "guard" {
    forward_to = argument.forward_to.value

    stage.template {
      source   = "safe_line"
      template = `{{- define "mask" -}}
        {{- $text := .text -}}
        {{- range .rules.values -}}
          {{- $text = regexReplaceAll .pattern $text .replacement -}}
        {{- end -}}
        {{- template "material" (dict "text" $text "rules" .rules "out" .out) -}}
      {{- end -}}
      {{- define "plain" -}}
        {{- $rest := .body -}}
        {{- $result := "" -}}
        {{- $assignment := .rules.assignment -}}
        {{- range regexFindAll $assignment $rest -1 -}}
          {{- $head := regexFind (printf "(?s)^.*?%s" $assignment) $rest -}}
          {{- if eq $head "" -}}{{- break -}}{{- end -}}
          {{- $rest = TrimPrefix $rest $head -}}
          {{- $raw := regexFind $.rules.value $rest -}}
          {{- $rest = TrimPrefix $rest $raw -}}
          {{- if or (regexMatch $.rules.header $head) (eq $raw "") (not (regexMatch $.rules.delimiter $rest)) -}}
            {{- $result = print $result $head $.rules.redacted -}}
            {{- $rest = "" -}}
            {{- break -}}
          {{- end -}}
          {{- $quote := regexFind "^['\"]" $raw -}}
          {{- $result = printf "%s%s%s%s%s" $result $head $quote $.rules.redacted $quote -}}
        {{- end -}}
        {{- template "mask" (dict "text" (print $result $rest) "rules" .rules "out" .out) -}}
      {{- end -}}
      {{- define "value" -}}
        {{- $value := .value -}}
        {{- if kindIs "map" $value -}}
          {{- $object := dict -}}
          {{- range $key, $item := $value -}}
            {{- $safe := dict -}}
            {{- template "mask" (dict "text" $key "rules" $.rules "out" $safe) -}}
            {{- $keyName := trimAll $.rules.spaceChars $key -}}
            {{- if or (regexMatch $.rules.sensitiveKey (regexReplaceAll "-" $keyName "_"))
                      (regexMatch $.rules.assignmentKey (print $keyName "=")) -}}
              {{- $_ := set $object $safe.value $.rules.redacted -}}
            {{- else -}}
              {{- $out := dict -}}
              {{- template "value" (dict "value" $item "state" $.state "rules" $.rules "out" $out) -}}
              {{- $_ := set $object $safe.value $out.value -}}
            {{- end -}}
          {{- end -}}
          {{- $value = $object -}}
        {{- else if and (kindIs "slice" $value) (gt (len $value) 0) -}}
          {{- $items := list -}}
          {{- range $item := $value -}}
            {{- $out := dict -}}
            {{- template "value" (dict "value" $item "state" $.state "rules" $.rules "out" $out) -}}
            {{- $items = append $items $out.value -}}
          {{- end -}}
          {{- $value = $items -}}
        {{- else if kindIs "string" $value -}}
          {{- $out := dict -}}
          {{- template "record" (dict "line" $value "state" .state "rules" .rules "out" $out) -}}
          {{- $value = $out.value -}}
        {{- end -}}
        {{- $_ := set .out "value" $value -}}
      {{- end -}}
      {{- define "material" -}}
        {{- $text := .text -}}
        {{- $rules := .rules -}}
        {{- $separators := regexSplit $rules.materialWord $text -1 -}}
        {{- $safe := index $separators 0 -}}
        {{- range $index, $word := regexFindAll $rules.materialWord $text -1 -}}
          {{- $candidate := trimAll $rules.trim $word -}}
          {{- if not (regexMatch $rules.numericField $candidate) -}}
            {{- $reference := regexMatch $rules.reference $candidate -}}
            {{- $between := regexSplit $rules.base64Token $word -1 -}}
            {{- $masked := index $between 0 -}}
            {{- range $position, $token := regexFindAll $rules.base64Token $word -1 -}}
              {{- if or (regexMatch $rules.base64Symbol $token)
                         (and (not $reference) (contains "/" $token))
                         (and (regexMatch $rules.digit $token)
                              (regexMatch $rules.upper $token)
                              (regexMatch $rules.lower $token)) -}}
                {{- $token = $rules.keyMaterialMask -}}
              {{- end -}}
              {{- $masked = print $masked $token (index $between (add $position 1)) -}}
            {{- end -}}
            {{- $word = $masked -}}
          {{- end -}}
          {{- $safe = print $safe $word (index $separators (add $index 1)) -}}
        {{- end -}}
        {{- $_ := set .out "value" $safe -}}
      {{- end -}}
      {{- define "json_member_count" -}}
        {{- $members := 0 -}}
        {{- range regexFindAll .pattern .body -1 -}}
          {{- if hasSuffix ":" . -}}{{- $members = add $members 1 -}}{{- end -}}
        {{- end -}}
        {{- $_ := set .out "members" $members -}}
      {{- end -}}
      {{- define "record" -}}
        {{- $line := .line -}}
        {{- if regexMatch .rules.pem $line -}}{{- $_ := set .state "drop" true -}}{{- end -}}
        {{- if not .state.drop -}}
          {{- $prefix := regexFind .rules.prefix $line -}}
          {{- $body := TrimPrefix $line $prefix -}}
          {{- $safePrefix := dict -}}
          {{- template "mask" (dict "text" $prefix "rules" .rules "out" $safePrefix) -}}
          {{- $parsed := fromJson $body -}}
          {{- $out := dict -}}
          {{- if or (kindIs "map" $parsed) (kindIs "slice" $parsed) -}}
            {{- template "value" (dict "value" $parsed "state" .state "rules" .rules "out" $out) -}}
            {{- $safeBody := mustToJson $out.value -}}
            {{- if eq $safeBody (mustToJson $parsed) -}}
              {{- /* A parser can discard duplicate members even when masking changes nothing. */ -}}
              {{- $inputMembers := dict -}}
              {{- $safeMembers := dict -}}
              {{- template "json_member_count" (dict "pattern" .rules.jsonMember "body" $body "out" $inputMembers) -}}
              {{- template "json_member_count" (dict "pattern" .rules.jsonMember "body" $safeBody "out" $safeMembers) -}}
              {{- if eq $inputMembers.members $safeMembers.members -}}{{- $safeBody = $body -}}{{- end -}}
            {{- end -}}
            {{- $line = print $safePrefix.value $safeBody -}}
          {{- else -}}
            {{- template "plain" (dict "body" $body "rules" .rules "out" $out) -}}
            {{- $line = print $safePrefix.value $out.value -}}
          {{- end -}}
        {{- end -}}
        {{- $_ := set .out "value" $line -}}
      {{- end -}}
@RULES@
      {{- $state := dict "drop" false -}}
      {{- $out := dict -}}
      {{- template "record" (dict "line" .Entry "state" $state "rules" $rules "out" $out) -}}
      {{- if not $state.drop -}}{{ $out.value }}{{- end -}}`
    }
    stage.drop {
      source              = "safe_line"
      expression          = `^$`
      drop_counter_reason = "unsafe_log_line"
    }
    stage.output {
      source = "safe_line"
    }
  }

  export "receiver" {
    value = loki.process.guard.receiver
  }
}
'''.strip("\n")


def go_pattern(pattern: re.Pattern) -> str:
    flags = "".join(flag for flag, mask in (("i", re.I), ("s", re.S)) if pattern.flags & mask)
    return (f"(?{flags})" if flags else "") + pattern.pattern


def go_replacement(replacement: str) -> str:
    return re.sub(r"\\([0-9]+)", lambda match: "$" + "{" + match[1] + "}", replacement)


def go_string(value: str) -> str:
    # The surrounding Alloy template uses a raw string.
    return json.dumps(value).replace("`", r"\u0060")


def render_guard() -> str:
    masks = [
        (go_pattern(pattern), go_replacement(replacement))
        for pattern, replacement in (*redact._VALUE_PATTERNS, (redact._NAMES, redact._NAME_REPLACEMENT))
    ]
    assignment = go_pattern(redact._LOG_ASSIGNMENT)
    rules = {
        "prefix": go_pattern(redact._LOG_PREFIX),
        "pem": go_pattern(redact.PEM_MARKER),
        "header": rf"(?i)\b(?:{redact._LOG_HEADER_NAME}){redact._LOG_ASSIGNMENT_SEPARATOR}$",
        "assignment": assignment,
        "assignmentKey": rf"^(?:{assignment})$",
        "value": rf"(?i)^{redact._LOG_VALUE_BODY}",
        "delimiter": rf"^(?:$|{redact._LOG_VALUE_DELIMITER})",
        "sensitiveKey": go_pattern(redact._SENSITIVE_KEY),
        "redacted": redact._REDACTED,
        "spaceChars": redact._LOG_WHITESPACE_CHARS,
        "materialWord": go_pattern(redact._LOG_MATERIAL_WORD),
        "trim": redact._KEY_MATERIAL_TRIM,
        "base64Token": go_pattern(redact._BASE64_TOKEN),
        "base64Symbol": go_pattern(redact._BASE64_SYMBOL),
        "digit": go_pattern(redact._ASCII_DIGIT),
        "upper": go_pattern(redact._ASCII_UPPER),
        "lower": go_pattern(redact._ASCII_LOWER),
        "reference": go_pattern(redact._LOG_REFERENCE),
        "numericField": go_pattern(redact._LOG_NUMERIC_FIELD),
        "keyMaterialMask": redact._KEY_MATERIAL_MASK,
        "jsonMember": go_pattern(redact._JSON_STRING_OR_MEMBER),
    }
    lines = ['      {{- $rules := dict']
    lines.extend(f'        "{key}" {go_string(value)}' for key, value in rules.items())
    lines.append('        "values" (list')
    lines.extend(f'          (dict "pattern" {go_string(pattern)} "replacement" {go_string(replacement)})'
                 for pattern, replacement in masks)
    lines.append('        ) -}}')
    return indent(GUARD.replace("@RULES@", "\n".join(lines)), "    ")


def render_config(config: str) -> str:
    if config.count(BEGIN + "\n") != 1 or config.count(END + "\n") != 1:
        raise ValueError(f"{CONFIG} needs exactly one generated guard block")
    before, rest = config.split(BEGIN + "\n")
    _, after = rest.split(END + "\n")
    return f"{before}{BEGIN}\n{render_guard()}\n{END}\n{after}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the checked-in guard is stale")
    args = parser.parse_args()
    current = CONFIG.read_text(encoding="utf-8")
    rendered = render_config(current)
    if args.check:
        if current != rendered:
            print("Alloy redaction guard is stale. Run python3 scripts/render-alloy-redaction.py.", file=sys.stderr)
            return 1
    elif current != rendered:
        CONFIG.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

// Standalone offline golden runner for the Alloy stages extracted by test_logs_grafana.py.
package main

import (
	"bytes"
	"encoding/json"
	"os"
	"reflect"
	"regexp"
	"strings"
	"text/template"
	"time"
)

type stage struct {
	Kind, Expression, Replacement string
}

type entry struct {
	Stream, Line string
	AfterMS      int
}

type fixture struct {
	MessageFields                           []string
	Frame, Firstline, Timestamp, ParsedTime string
	MaxLines                                int
	MaxWaitMS                               int
	GuardTemplate, GuardDrop                string
	GuardCases                              [][]entry
	Join                                    []stage
	Cases                                   [][]entry
	Timestamps                              []string
}

var functions = template.FuncMap{
	"list": func(values ...any) []any { return values },
	"dict": func(pairs ...any) map[string]any {
		result := make(map[string]any)
		for i := 0; i < len(pairs); i += 2 {
			result[pairs[i].(string)] = pairs[i+1]
		}
		return result
	},
	"set": func(data map[string]any, key string, value any) map[string]any {
		data[key] = value
		return data
	},
	"append": func(list []any, item any) []any { return append(list, item) },
	"kindIs": func(kind string, value any) bool {
		return reflect.ValueOf(value).Kind().String() == kind
	},
	"fromJson": func(value string) any {
		var out any
		if json.Unmarshal([]byte(value), &out) != nil {
			return nil
		}
		return out
	},
	"mustToJson": func(value any) (string, error) {
		result, err := json.Marshal(value)
		return string(result), err
	},
	"TrimPrefix": strings.TrimPrefix,
	"TrimSpace":  strings.TrimSpace,
	"contains":   func(substr, value string) bool { return strings.Contains(value, substr) },
	"hasSuffix":  func(suffix, value string) bool { return strings.HasSuffix(value, suffix) },
	"trimAll":    func(cutset, value string) string { return strings.Trim(value, cutset) },
	"add":        func(left, right int) int { return left + right },
	"regexFind": func(pattern, value string) string {
		return regexp.MustCompile(pattern).FindString(value)
	},
	"regexFindAll": func(pattern, value string, count int) []string {
		return regexp.MustCompile(pattern).FindAllString(value, count)
	},
	"regexReplaceAll": func(pattern, value, replacement string) string {
		return regexp.MustCompile(pattern).ReplaceAllString(value, replacement)
	},
	"regexSplit": func(pattern, value string, count int) []string {
		return regexp.MustCompile(pattern).Split(value, count)
	},
	"regexMatch": func(pattern, value string) bool {
		return regexp.MustCompile(pattern).MatchString(value)
	},
	"toDate": func(layout, value string) time.Time {
		stamp, _ := time.ParseInLocation(layout, value, time.Local)
		return stamp
	},
}

func guard(config fixture, input []entry) []entry {
	check := template.Must(template.New("guard").Funcs(functions).Parse(config.GuardTemplate))
	drop := regexp.MustCompile(config.GuardDrop)
	var kept []entry
	for _, row := range input {
		row.Line = execute(check, map[string]string{"Entry": row.Line})
		if drop.MatchString(row.Line) {
			row.Line = ""
		}
		kept = append(kept, row)
	}
	return kept
}

func execute(t *template.Template, data map[string]string) string {
	var result bytes.Buffer
	if err := t.Execute(&result, data); err != nil {
		panic(err)
	}
	return result.String()
}

func process(stages []stage, line string) (string, bool) {
	for _, rule := range stages {
		pattern := regexp.MustCompile(rule.Expression)
		if rule.Kind == "drop" {
			if pattern.MatchString(line) {
				return "", false
			}
			continue
		}
		// Alloy replaces captures, leaving uncaptured context intact.
		original := line
		var result strings.Builder
		offset := 0
		for _, match := range pattern.FindAllStringSubmatchIndex(original, -1) {
			for group := 2; group < len(match); group += 2 {
				start, end := match[group], match[group+1]
				if start < offset {
					continue
				}
				result.WriteString(original[offset:start])
				result.WriteString(rule.Replacement)
				offset = end
			}
		}
		result.WriteString(original[offset:])
		line = result.String()
	}
	return line, true
}

func run(config fixture, input []entry) map[string][]string {
	frame := template.Must(template.New("frame").Funcs(functions).Parse(config.Frame))
	firstline := regexp.MustCompile(config.Firstline)
	buffers := make(map[string][]string)
	last := make(map[string]int)
	now := 0
	result := make(map[string][]string)
	emit := func(stream, record string) {
		if line, keep := process(config.Join, record); keep {
			result[stream] = append(result[stream], line)
		}
	}
	flush := func(stream string) {
		if len(buffers[stream]) > 0 {
			emit(stream, strings.Join(buffers[stream], "\n"))
		}
		buffers[stream] = nil
	}
	for _, row := range input {
		now += row.AfterMS
		for stream := range buffers {
			if now-last[stream] >= config.MaxWaitMS {
				flush(stream)
				delete(buffers, stream)
			}
		}
		if row.Line == "" {
			continue
		}
		data := map[string]string{"Entry": row.Line}
		var wrapper map[string]any
		if json.Unmarshal([]byte(row.Line), &wrapper) == nil {
			for _, field := range config.MessageFields {
				if msg, ok := wrapper[field].(string); ok && msg != "" {
					data["wrapped_message"] = msg
					break
				}
			}
		}
		line := execute(frame, data)
		if firstline.MatchString(line) {
			flush(row.Stream)
		} else if _, active := buffers[row.Stream]; !active {
			emit(row.Stream, line)
			continue
		}
		buffers[row.Stream] = append(buffers[row.Stream], line)
		last[row.Stream] = now
		if len(buffers[row.Stream]) == config.MaxLines {
			flush(row.Stream)
		}
	}
	for stream := range buffers {
		flush(stream)
	}
	return result
}

func main() {
	var config fixture
	if err := json.NewDecoder(os.Stdin).Decode(&config); err != nil {
		panic(err)
	}
	var output struct {
		Cases, GuardCases []map[string][]string
		Timestamps        []string
	}
	for _, input := range config.Cases {
		output.Cases = append(output.Cases, run(config, guard(config, input)))
	}
	for _, input := range config.GuardCases {
		output.GuardCases = append(output.GuardCases, run(config, guard(config, input)))
	}
	expression := regexp.MustCompile(config.Timestamp)
	parsed := template.Must(template.New("timestamp").Funcs(functions).Parse(config.ParsedTime))
	for _, line := range config.Timestamps {
		data := map[string]string{}
		if match := expression.FindStringSubmatch(line); match != nil {
			data["original_time"] = match[expression.SubexpIndex("original_time")]
		}
		output.Timestamps = append(output.Timestamps, execute(parsed, data))
	}
	if err := json.NewEncoder(os.Stdout).Encode(output); err != nil {
		panic(err)
	}
}

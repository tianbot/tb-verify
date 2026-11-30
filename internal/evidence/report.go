package evidence

import (
	"bytes"
	"fmt"
	"html"
	"html/template"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type reportRow struct{ Label, Value string }
type reportSection struct {
	Title string
	Rows  []reportRow
}

func (a Archive) sections() []reportSection {
	meta, result := a.Metadata, a.Results
	sections := []reportSection{{"会话", []reportRow{
		{"会话 ID", meta.RunID}, {"产品", meta.ProductID}, {"设备", meta.DeviceID}, {"硬件修订", meta.Revision},
		{"插件版本", meta.PluginID + " @ " + meta.PluginVersion}, {"插件 SHA-256", meta.PluginDigest},
		{"基线 SHA-256", meta.BaselineDigest}, {"运行计划 SHA-256", meta.PlanDigest}, {"报告 SHA-256", a.Digest},
		{"开始时间 UTC", meta.Started.UTC().Format(time.RFC3339)}, {"结束时间 UTC", result.Finished.UTC().Format(time.RFC3339)},
		{"运行状态", result.State}, {"整机自动结论", result.Conclusion}, {"原因", result.Reason},
		{"取消", fmt.Sprint(result.Cancelled)}, {"需要恢复", fmt.Sprint(result.RecoveryRequired)}, {"运行错误", result.Error},
	}}}
	for _, check := range a.Checks() {
		section := reportSection{"检测项 " + check.CheckID, []reportRow{
			{"自动判定", check.Verdict}, {"原因代码", check.ReasonCode}, {"说明", check.Message},
			{"判定依据", string(check.Criteria)}, {"证据引用", strings.Join(check.References(), ", ")},
		}}
		for _, measurement := range check.Measurements {
			section.Rows = append(section.Rows, reportRow{measurement.Key, fmt.Sprintf("%s %s · %s · %s · %s",
				measurement.Value, measurement.Unit, measurement.Quality, measurement.ObservedAt, strings.Join(measurement.ArtifactIDs, ", "))})
		}
		sections = append(sections, section)
	}
	artifacts := reportSection{Title: "证据清单"}
	files := make(map[string]File, len(a.Manifest.Files))
	for _, file := range a.Manifest.Files {
		files[file.Path] = file
	}
	for _, item := range a.Manifest.Artifacts {
		file := files[artifactPath(item.ID)]
		value := fmt.Sprintf("%s · %s · 步骤 %s · %s · %d B · SHA-256 %s",
			item.Name, item.Kind, item.StepID, file.Path, file.Size, file.SHA256)
		if len(item.DerivedFrom) > 0 {
			value += " · 派生自 " + strings.Join(item.DerivedFrom, ", ")
		}
		artifacts.Rows = append(artifacts.Rows, reportRow{item.ID, value})
	}
	if len(artifacts.Rows) == 0 {
		artifacts.Rows = append(artifacts.Rows, reportRow{"状态", "本轮未采集证据文件"})
	}
	sections = append(sections, artifacts)
	reviews := reportSection{Title: "人工复核操作日志"}
	for _, review := range a.Reviews {
		status := "撤销"
		if review.Reviewed {
			status = "已复核"
		}
		reviews.Rows = append(reviews.Rows, reportRow{review.CheckID + " · " + status,
			fmt.Sprintf("%s · %s · %s · %s", review.Time.UTC().Format(time.RFC3339), review.Operator, review.ID, review.Reason)})
	}
	if len(reviews.Rows) == 0 {
		reviews.Rows = append(reviews.Rows, reportRow{"状态", "暂无人工复核"})
	}
	return append(sections, reviews)
}

var reportHTML = template.Must(template.New("report").Parse(`<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TB Verify 检测报告</title><style>
body{font:15px/1.55 system-ui,sans-serif;max-width:1000px;margin:2rem auto;padding:0 1.5rem;color:#172336}
h1,h2{line-height:1.25}h2{margin-top:1.8em}table{border-collapse:collapse;width:100%;table-layout:fixed}
th,td{text-align:left;vertical-align:top;padding:.4rem .65rem;border-bottom:1px solid #dbe2ec;overflow-wrap:anywhere;white-space:pre-wrap}
th{width:25%;color:#314863}tr{break-inside:avoid}h2{break-after:avoid}
</style></head><body><h1>TB Verify 检测报告</h1>
{{range .}}<section><h2>{{.Title}}</h2><table>{{range .Rows}}
<tr><th scope="row">{{.Label}}</th><td>{{.Value}}</td></tr>{{end}}</table></section>{{end}}
</body></html>`))

func (a Archive) HTML() ([]byte, error) {
	var out bytes.Buffer
	err := reportHTML.Execute(&out, a.sections())
	return out.Bytes(), err
}

func (a Archive) Markdown() []byte {
	var out strings.Builder
	out.WriteString("# TB Verify 检测报告\n")
	for _, section := range a.sections() {
		fmt.Fprintf(&out, "\n## %s\n\n", markdownText(section.Title))
		for _, row := range section.Rows {
			fmt.Fprintf(&out, "- **%s** — %s\n", markdownText(row.Label), markdownText(row.Value))
		}
	}
	return []byte(out.String())
}

func markdownText(text string) string {
	text = strings.NewReplacer("\r\n", " ↵ ", "\r", " ↵ ", "\n", " ↵ ").Replace(text)
	return strings.NewReplacer(`\`, `\\`, "`", "\\`", "*", "\\*", "_", "\\_", "[", "\\[", "]", "\\]", "#", "\\#", "!", "\\!", "~", "\\~").Replace(html.EscapeString(text))
}

func Export(path string, data []byte) error {
	root, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer root.Close()
	return write(root, filepath.Base(path), data)
}

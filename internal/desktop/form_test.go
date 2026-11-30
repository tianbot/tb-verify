package desktop

import (
	"testing"
)

func TestFormInputAndConditionalFields(t *testing.T) {
	form, err := parseForm([]byte(`{"blocks":[{"id":"connection","kind":"form","props":{"fields":[
		{"id":"mode","kind":"boolean","label":"Use port","required":true},
		{"id":"port","kind":"number","label":"Port","required":true,"visibleWhen":{"op":"eq","field":"mode","value":true}},
		{"id":"private","kind":"secret","label":"Credential","required":false}
	]}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	port := form.fields["port"]
	port.text = "invalid"
	data, err := form.values()
	if err != nil || string(data) != `{"mode":false}` {
		t.Fatalf("hidden input escaped form: %s, %v", data, err)
	}
	form.fields["mode"].checked = true
	if _, err := form.values(); err == nil {
		t.Fatal("invalid numeric input passed")
	}
	port.text = "22"
	data, err = form.values()
	if err != nil || string(data) != `{"mode":true,"port":22}` {
		t.Fatalf("unexpected public inputs: %s, %v", data, err)
	}
}

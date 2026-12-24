//go:build windows && amd64

package main

import (
	"reflect"
	"testing"
)

// Exercise the real Windows DROPFILES format without touching the user's clipboard.
func TestDropFiles(t *testing.T) {
	paths := []string{`C:\Users\Example\Downloads\图表 01.txt`, `D:\tmp\数据 🎈.zip`}
	h := dropHandle(paths)
	if h == 0 {
		t.Fatal("allocation")
	}
	defer kernel.NewProc("GlobalFree").Call(h)
	got, e := dropPaths(h)
	if e != nil || !reflect.DeepEqual(got, paths) {
		t.Fatal(got, e)
	}
}

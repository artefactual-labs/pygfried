package main

// #include <stdlib.h>
// #include <Python.h>
// extern PyObject* Pygfried_BatchPath(PyObject*, char**);
// extern unsigned long long Pygfried_ScannerHandle(PyObject*);
// extern PyObject* Pygfried_Py_RETURN_NONE();
// extern PyObject* Pygfried_GoError;
// extern PyObject* Pygfried_EmptySourceError;
// extern PyObject* Pygfried_json_loads(PyObject*);
import "C"

import (
	"errors"
	"fmt"
	"runtime"
	"runtime/cgo"
	"unsafe"

	"github.com/artefactual-labs/pygfried"
	"github.com/richardlehane/siegfried"
)

// withoutGIL detaches the calling thread while Go loads signatures or scans
// files. The callback must use only Go values and must not call Python. CPython
// needs its thread state restored on the same OS thread before we return.
func withoutGIL[T any](call func() (T, error)) (T, error) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	state := C.PyEval_SaveThread()
	defer C.PyEval_RestoreThread(state)
	return call()
}

func raise(err error) *C.PyObject {
	setError(err)
	return nil
}

func setError(err error) {
	tp := C.Pygfried_GoError
	if errors.Is(err, siegfried.ErrEmpty) {
		tp = C.Pygfried_EmptySourceError
	}
	cstr := C.CString(err.Error())
	C.PyErr_SetString(tp, cstr)
	C.free(unsafe.Pointer(cstr))
}

func stringToPy(s string) *C.PyObject {
	cstr := C.CString(s)
	pystr := C.PyUnicode_FromString(cstr)
	C.free(unsafe.Pointer(cstr))
	return pystr
}

func stringToPyOrNone(s string) *C.PyObject {
	if s == "" {
		return C.Pygfried_Py_RETURN_NONE()
	} else {
		return stringToPy(s)
	}
}

// On failure the Python exception is already set, possibly by __fspath__.
func batchPaths(obj *C.PyObject) ([]string, bool) {
	size := C.PyList_Size(obj)
	if size < 0 {
		return nil, false
	}

	paths := make([]string, int(size))
	for idx := C.Py_ssize_t(0); idx < size; idx++ {
		item := C.PyList_GetItem(obj, idx)
		var data *C.char
		path := C.Pygfried_BatchPath(item, &data)
		if path == nil {
			return nil, false
		}
		paths[int(idx)] = C.GoString(data)
		C.Py_DecRef(path)
	}

	return paths, true
}

func runJSONScan(scan func() (string, error)) *C.PyObject {
	jsonResult, err := withoutGIL(scan)
	if err != nil {
		return raise(err)
	}
	pyStr := stringToPy(jsonResult)
	if pyStr == nil {
		return raise(fmt.Errorf("Failed to convert string to Python object"))
	}

	result := C.Pygfried_json_loads(pyStr)
	C.Py_DecRef(pyStr)

	return result
}

func scannerFromPy(self *C.PyObject) (*pygfried.Scanner, error) {
	handle := cgo.Handle(C.Pygfried_ScannerHandle(self))
	scanner, ok := handle.Value().(*pygfried.Scanner)
	if !ok {
		return nil, fmt.Errorf("invalid scanner handle")
	}
	return scanner, nil
}

//export scanner_create
func scanner_create(profile *C.char, signature *C.char) C.ulonglong {
	var opts pygfried.ScannerOptions
	if profile != nil {
		opts.Profile = C.GoString(profile)
	}
	if signature != nil {
		opts.Signature = C.GoString(signature)
	}

	scanner, err := withoutGIL(func() (*pygfried.Scanner, error) {
		return pygfried.NewScanner(opts)
	})
	if err != nil {
		setError(err)
		return 0
	}

	return C.ulonglong(cgo.NewHandle(scanner))
}

//export scanner_delete
func scanner_delete(value C.ulonglong) {
	cgo.Handle(value).Delete()
}

//export scanner_profile
func scanner_profile(self *C.PyObject) *C.PyObject {
	scanner, err := scannerFromPy(self)
	if err != nil {
		return raise(err)
	}
	return stringToPyOrNone(scanner.Profile())
}

//export scanner_signature
func scanner_signature(self *C.PyObject) *C.PyObject {
	scanner, err := scannerFromPy(self)
	if err != nil {
		return raise(err)
	}
	return stringToPyOrNone(scanner.Signature())
}

//export Pygfried_Identify
func Pygfried_Identify(self *C.PyObject, path *C.char, detailed C.int) *C.PyObject {
	identifyFile, identifyJSON := pygfried.Identify, pygfried.IdentifyWithJSON
	if self != nil {
		scanner, err := scannerFromPy(self)
		if err != nil {
			return raise(err)
		}
		identifyFile, identifyJSON = scanner.Identify, scanner.IdentifyWithJSON
	}

	filename := C.GoString(path)
	if detailed != 0 {
		return runJSONScan(func() (string, error) {
			return identifyJSON(filename)
		})
	}
	res, err := withoutGIL(func() (*pygfried.Result, error) {
		return identifyFile(filename)
	})
	if err != nil {
		return raise(err)
	}
	if len(res.Identifiers) == 0 {
		return C.Pygfried_Py_RETURN_NONE()
	}
	return stringToPyOrNone(res.Identifiers[0])
}

//export Pygfried_IdentifyMany
func Pygfried_IdentifyMany(self, list *C.PyObject, workers C.int) *C.PyObject {
	identifyMany := pygfried.IdentifyAllWithJSONOptions
	if self != nil {
		scanner, err := scannerFromPy(self)
		if err != nil {
			return raise(err)
		}
		identifyMany = scanner.IdentifyAllWithJSONOptions
	}

	paths, ok := batchPaths(list)
	if !ok {
		return nil
	}
	opts := pygfried.IdentifyOptions{Workers: int(workers)}
	return runJSONScan(func() (string, error) {
		return identifyMany(paths, opts)
	})
}

//export Pygfried_IdentifyDir
func Pygfried_IdentifyDir(self *C.PyObject, path *C.char, recursive, workers, followSymlinks C.int) *C.PyObject {
	identifyDir := pygfried.IdentifyDirWithJSON
	if self != nil {
		scanner, err := scannerFromPy(self)
		if err != nil {
			return raise(err)
		}
		identifyDir = scanner.IdentifyDirWithJSON
	}

	dir := C.GoString(path)
	opts := pygfried.IdentifyDirOptions{
		Recursive:      recursive != 0,
		Workers:        int(workers),
		FollowSymlinks: followSymlinks != 0,
	}
	return runJSONScan(func() (string, error) {
		return identifyDir(dir, opts)
	})
}

//export version
func version(self *C.PyObject) *C.PyObject {
	v := pygfried.Version()

	return stringToPyOrNone(v)
}

func main() {}

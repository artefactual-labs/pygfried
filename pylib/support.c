#include <Python.h>
#include <string.h>

/* Go entry points. A NULL scanner selects the module's default scanner. */
PyObject* Pygfried_Identify(PyObject*, char*, int);
PyObject* Pygfried_IdentifyMany(PyObject*, PyObject*, int);
PyObject* Pygfried_IdentifyDir(PyObject*, char*, int, int, int);
unsigned long long scanner_create(char*, char*);
void scanner_delete(unsigned long long);
PyObject* scanner_profile(PyObject*);
PyObject* scanner_signature(PyObject*);
PyObject* version(PyObject*);

typedef struct {
    PyObject_HEAD
    unsigned long long handle;
} PygfriedScanner;

/* The module and Scanner share wrappers. Only instances own a cgo handle. */
static PyObject* scanner_for_call(PyObject* self) {
    return PyModule_Check(self) ? NULL : self;
}

unsigned long long Pygfried_ScannerHandle(PyObject* self) {
    return ((PygfriedScanner*)self)->handle;
}

/* Go cannot access C macros. */
PyObject* Pygfried_Py_RETURN_NONE() {
    Py_RETURN_NONE;
}

/* Exception types. */
PyObject* Pygfried_GoError;
PyObject* Pygfried_EmptySourceError;

/* JSON loading function used by Go. */
PyObject* Pygfried_json_loads(PyObject* json_str) {
    PyObject* json_module = PyImport_ImportModule("json");
    if (!json_module) {
        return NULL;
    }

    PyObject* loads_func = PyObject_GetAttrString(json_module, "loads");
    Py_DECREF(json_module);
    if (!loads_func) {
        return NULL;
    }

    PyObject* result = PyObject_CallFunctionObjArgs(loads_func, json_str, NULL);
    Py_DECREF(loads_func);

    return result;
}

static int validate_workers(int workers) {
    if (workers < 1 || workers > 1024) {
        PyErr_SetString(PyExc_ValueError, "workers must be between 1 and 1024");
        return 0;
    }
    return 1;
}

/* The returned reference keeps the UTF-8 buffer alive even when __fspath__
 * creates a temporary string. "s" retains the original UTF-8 and null checks. */
static PyObject* text_path(PyObject* obj, char** utf8, int batch) {
    PyObject* path = PyOS_FSPath(obj);
    if (path && PyArg_Parse(path, "s", utf8)) {
        return path;
    }

    /* Keep the batch API's GoError for invalid entries. A ValueError from
     * __fspath__ itself doesn't indicate a null byte in a resolved path. */
    if (batch) {
        if (PyErr_ExceptionMatches(PyExc_TypeError) ||
            (path && PyErr_ExceptionMatches(PyExc_UnicodeError))) {
            PyErr_SetString(Pygfried_GoError, "paths must contain only strings");
        } else if (path && PyErr_ExceptionMatches(PyExc_ValueError)) {
            PyErr_SetString(Pygfried_GoError, "paths must not contain null bytes");
        }
    }
    Py_XDECREF(path);
    return NULL;
}

PyObject* Pygfried_BatchPath(PyObject* paths, Py_ssize_t index, char** utf8) {
    /* PySequence_GetItem returns a strong reference on both the stable ABI
     * and free-threaded builds. Keep it until __fspath__ has finished. */
    PyObject* item = PySequence_GetItem(paths, index);
    if (!item) {
        return NULL;
    }
    PyObject* path = text_path(item, utf8, 1);
    Py_DECREF(item);
    return path;
}

typedef struct {
    PyObject* text;
    char* data;
} PygfriedPath;

/* Validate the path before later arguments, as the "s" parser did. Python
 * calls the converter again with NULL if it fails to parse a later argument. */
static int convert_path(PyObject* obj, void* target) {
    PygfriedPath* path = target;
    if (!obj) {
        Py_CLEAR(path->text);
        return 1;
    }
    PygfriedPath resolved;
    resolved.text = text_path(obj, &resolved.data, 0);
    if (!resolved.text) {
        return 0;
    }
    *path = resolved;
    return Py_CLEANUP_SUPPORTED;
}

static PyObject* pygfried_identify_wrapper(PyObject* self, PyObject* args, PyObject* kwargs) {
    PygfriedPath path;
    int use_detailed = 0;
    static char* kwlist[] = {"path", "detailed", NULL};

    if (!PyArg_ParseTupleAndKeywords(
        args, kwargs, "O&|p", kwlist, convert_path, &path, &use_detailed
    )) {
        return NULL;
    }

    PyObject* result = Pygfried_Identify(scanner_for_call(self), path.data, use_detailed);
    Py_DECREF(path.text);
    return result;
}

static PyObject* pygfried_identify_many_wrapper(PyObject* self, PyObject* args, PyObject* kwargs) {
    PyObject* paths_obj = NULL;
    int workers = 1;
    static char* kwlist[] = {"paths", "workers", NULL};

    if (PyTuple_Size(args) > 1) {
        PyErr_SetString(PyExc_TypeError, "identify_many() takes 1 positional argument");
        return NULL;
    }
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|i", kwlist, &paths_obj, &workers)) {
        return NULL;
    }
    if (PyUnicode_Check(paths_obj)) {
        PyErr_SetString(PyExc_TypeError, "identify_many() paths must be an iterable of strings, not a string");
        return NULL;
    }
    if (!validate_workers(workers)) {
        return NULL;
    }

    PyObject* paths_list = PySequence_List(paths_obj);
    if (!paths_list) {
        return NULL;
    }

    PyObject* result = Pygfried_IdentifyMany(scanner_for_call(self), paths_list, workers);
    Py_DECREF(paths_list);
    return result;
}

static PyObject* pygfried_identify_dir_wrapper(PyObject* self, PyObject* args, PyObject* kwargs) {
    PygfriedPath path;
    PyObject* recursive_obj = Py_True;
    int workers = 1;
    PyObject* follow_symlinks_obj = Py_False;
    static char* kwlist[] = {"path", "recursive", "workers", "follow_symlinks", NULL};

    if (PyTuple_Size(args) > 1) {
        PyErr_SetString(PyExc_TypeError, "identify_dir() takes 1 positional argument");
        return NULL;
    }
    if (!PyArg_ParseTupleAndKeywords(
        args, kwargs, "O&|OiO", kwlist,
        convert_path, &path, &recursive_obj, &workers, &follow_symlinks_obj
    )) {
        return NULL;
    }
    PyObject* result = NULL;
    if (!validate_workers(workers)) {
        goto done;
    }
    int recursive = PyObject_IsTrue(recursive_obj);
    if (recursive == -1) {
        goto done;
    }
    int follow_symlinks = PyObject_IsTrue(follow_symlinks_obj);
    if (follow_symlinks == -1) {
        goto done;
    }

    result = Pygfried_IdentifyDir(
        scanner_for_call(self), path.data, recursive, workers, follow_symlinks
    );
done:
    Py_DECREF(path.text);
    return result;
}

static PyObject* pygfried_scanner_new(
    PyTypeObject* type,
    PyObject* args,
    PyObject* kwargs
) {
    char* profile = NULL;
    PyObject* signature_obj = Py_None;
    static char* kwlist[] = {"profile", "signature", NULL};

    if (!PyArg_ParseTupleAndKeywords(
        args,
        kwargs,
        "|$zO:Scanner",
        kwlist,
        &profile,
        &signature_obj
    )) {
        return NULL;
    }
    char* signature = NULL;
    PyObject* path = NULL;
    if (signature_obj != Py_None) {
        path = text_path(signature_obj, &signature, 0);
        if (!path) {
            return NULL;
        }
    }
    if (profile && signature) {
        Py_DECREF(path);
        PyErr_SetString(
            PyExc_ValueError,
            "profile and signature are mutually exclusive"
        );
        return NULL;
    }
    if (signature && signature[0] == '\0') {
        Py_DECREF(path);
        PyErr_SetString(PyExc_ValueError, "signature must not be empty");
        return NULL;
    }
    if (
        profile &&
        strcmp(profile, "default") != 0 &&
        strcmp(profile, "archivematica") != 0
    ) {
        PyErr_Format(PyExc_ValueError, "unknown profile \"%s\"", profile);
        return NULL;
    }

    unsigned long long handle = scanner_create(profile, signature);
    Py_XDECREF(path);
    if (!handle) {
        return NULL;
    }

    PygfriedScanner* self = (PygfriedScanner*)PyType_GenericAlloc(type, 0);
    if (!self) {
        scanner_delete(handle);
        return NULL;
    }
    self->handle = handle;
    return (PyObject*)self;
}

static void pygfried_scanner_dealloc(PyObject* self) {
    PyTypeObject* type = Py_TYPE(self);
    PygfriedScanner* scanner = (PygfriedScanner*)self;
    if (scanner->handle) {
        scanner_delete(scanner->handle);
        scanner->handle = 0;
    }

    freefunc free_func = (freefunc)PyType_GetSlot(type, Py_tp_free);
    free_func(self);
    Py_DECREF((PyObject*)type);
}

static PyObject* pygfried_scanner_profile_getter(PyObject* self, void* closure) {
    return scanner_profile(self);
}

static PyObject* pygfried_scanner_signature_getter(PyObject* self, void* closure) {
    return scanner_signature(self);
}

static const char identify_doc[] =
    "identify(path, detailed=False)\n"
    "--\n"
    "\n"
    "Identify one file given a str or os.PathLike[str] path.\n"
    "By default, return the first format identifier as a\n"
    "string, such as 'fmt/13', or 'UNKNOWN' for an unidentified format. Return\n"
    "None if there are no identifiers or the first identifier is empty.\n"
    "\n"
    "When detailed is true, return a detailed siegfried-style result dictionary.";

static const char identify_many_doc[] =
    "identify_many(paths, *, workers=1)\n"
    "--\n"
    "\n"
    "Identify an iterable of str or os.PathLike[str] paths and return a detailed\n"
    "siegfried-style result dictionary. The workers argument controls Go-side concurrency.";

static const char identify_dir_doc[] =
    "identify_dir(path, *, recursive=True, workers=1, follow_symlinks=False)\n"
    "--\n"
    "\n"
    "Identify regular files under a directory given as str or os.PathLike[str].\n"
    "Return a detailed siegfried-style result dictionary. The workers argument\n"
    "controls Go-side concurrency.";

static const char version_doc[] =
    "version()\n"
    "--\n"
    "\n"
    "Return the embedded siegfried version.";

static const char scanner_doc[] =
    "Scanner(*, profile=None, signature=None)\n"
    "--\n"
    "\n"
    "Create a reusable file format scanner. Select the embedded \"default\" or\n"
    "\"archivematica\" profile, or load a complete external signature database\n"
    "from a str or os.PathLike[str] path.";

static struct PyMethodDef scan_methods[] = {
    {
        "identify",
        (PyCFunction)pygfried_identify_wrapper,
        METH_VARARGS | METH_KEYWORDS,
        identify_doc,
    },
    {
        "identify_many",
        (PyCFunction)pygfried_identify_many_wrapper,
        METH_VARARGS | METH_KEYWORDS,
        identify_many_doc,
    },
    {
        "identify_dir",
        (PyCFunction)pygfried_identify_dir_wrapper,
        METH_VARARGS | METH_KEYWORDS,
        identify_dir_doc,
    },
    {NULL, NULL}
};

static struct PyMethodDef module_methods[] = {
    {"version", (PyCFunction)version, METH_NOARGS, version_doc},
    {NULL, NULL}
};

static PyGetSetDef scanner_getset[] = {
    {
        "profile",
        pygfried_scanner_profile_getter,
        NULL,
        "Selected bundled profile, or None for an external signature.",
        NULL,
    },
    {
        "signature",
        pygfried_scanner_signature_getter,
        NULL,
        "Logical filename of the loaded signature database.",
        NULL,
    },
    {NULL, NULL}
};

static PyType_Slot scanner_slots[] = {
    {Py_tp_doc, (void*)scanner_doc},
    {Py_tp_new, (void*)pygfried_scanner_new},
    {Py_tp_dealloc, (void*)pygfried_scanner_dealloc},
    {Py_tp_methods, (void*)scan_methods},
    {Py_tp_getset, (void*)scanner_getset},
    {0, NULL}
};

static PyType_Spec scanner_spec = {
    "pygfried.Scanner",
    sizeof(PygfriedScanner),
    0,
    Py_TPFLAGS_DEFAULT,
    scanner_slots,
};

static PyObject* _setup_module(PyObject* module) {
    if (module) {
#ifdef Py_GIL_DISABLED
        if (PyUnstable_Module_SetGIL(module, Py_MOD_GIL_NOT_USED) < 0) {
            Py_DECREF(module);
            return NULL;
        }
#endif
        if (PyModule_AddFunctions(module, module_methods) < 0) {
            Py_DECREF(module);
            return NULL;
        }

        Pygfried_GoError = PyErr_NewException("pygfried.GoError", PyExc_OSError, NULL);
        if (!Pygfried_GoError) {
            Py_DECREF(module);
            return NULL;
        }
        if (PyModule_AddObject(module, "GoError", Pygfried_GoError) < 0) {
            Py_DECREF(Pygfried_GoError);
            Py_DECREF(module);
            return NULL;
        }

        Pygfried_EmptySourceError = PyErr_NewExceptionWithDoc(
            "pygfried.EmptySourceError",
            "Exception raised when identifying an empty file without detailed results.",
            Pygfried_GoError,
            NULL
        );
        if (!Pygfried_EmptySourceError) {
            Py_DECREF(module);
            return NULL;
        }
        if (PyModule_AddObject(module, "EmptySourceError", Pygfried_EmptySourceError) < 0) {
            Py_DECREF(Pygfried_EmptySourceError);
            Py_DECREF(module);
            return NULL;
        }

        PyObject* scanner_type = PyType_FromSpec(&scanner_spec);
        if (!scanner_type) {
            Py_DECREF(module);
            return NULL;
        }
        if (PyModule_AddObject(module, "Scanner", scanner_type) < 0) {
            Py_DECREF(scanner_type);
            Py_DECREF(module);
            return NULL;
        }
    }
    return module;
}

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "pygfried",
    NULL,
    -1,
    scan_methods
};

PyMODINIT_FUNC PyInit_pygfried(void) {
    return _setup_module(PyModule_Create(&module));
}

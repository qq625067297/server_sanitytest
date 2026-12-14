import json
import os
import time


def save_data_file(data, filename):
    try:
        if isinstance(data, dict):
            data = data
        else:
            data = [d._asdict() for d in data]
    except AttributeError:
        data = [d for d in data]
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, sort_keys=True)


def read_data_file(filename, formate='json'):
    if formate == 'json':
        try:
            with open(filename, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
    else:
        with open(filename, "r", encoding="utf-8") as f:
            data = f.readlines()

    return data

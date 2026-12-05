import os
import random
import uuid
from locust import HttpUser, LoadTestShape, between, task


class TodoPlatformUser(HttpUser):
    wait_time = between(0.1, 0.5)

    def on_start(self):
        self.known_todo_ids = []

    @task(5)
    def get_todos(self):
        with self.client.get("/todos", name="GET /todos", timeout=10, catch_response=True) as resp:
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if isinstance(data, list) and data:
                        sample = data[-1]
                        if isinstance(sample, dict) and "id" in sample:
                            self.known_todo_ids.append(sample["id"])
                            if len(self.known_todo_ids) > 50:
                                self.known_todo_ids.pop(0)
                except Exception:
                    pass
                resp.success()
            elif resp.status_code == 0:
                resp.failure("TCP/Timeout (HTTP 0 during scale event)")
            else:
                resp.failure(f"HTTP {resp.status_code}")

    @task(3)
    def get_frontend(self):
        with self.client.get("/", name="GET / (frontend)", timeout=10, catch_response=True) as resp:
            if resp.status_code in (200, 304):
                resp.success()
            elif resp.status_code == 0:
                resp.failure("TCP/Timeout (HTTP 0 during scale event)")
            else:
                resp.failure(f"HTTP {resp.status_code}")

    @task(2)
    def create_todo(self):
        short_id = uuid.uuid4().hex[:8]
        item_text = f"KubeOpt synthetic task {short_id}"
        payload = {
            "todo": item_text,
            "text": item_text,
            "title": item_text,
            "task": item_text,
            "done": False,
        }
        with self.client.post("/todos", json=payload, name="POST /todos", timeout=10, catch_response=True) as resp:
            if resp.status_code in (200, 201):
                resp.success()
            elif resp.status_code == 0:
                resp.failure("TCP/Timeout (HTTP 0 during scale event)")
            else:
                resp.failure(f"HTTP {resp.status_code}: {resp.text[:80]}")

    @task(1)
    def update_todo(self):
        if not self.known_todo_ids:
            return
        todo_id = random.choice(self.known_todo_ids)
        payload = {
            "todo": f"Updated task {todo_id}",
            "text": f"Updated task {todo_id}",
            "done": True,
        }
        with self.client.put(f"/todos/{todo_id}", json=payload, name="PUT /todos/:id", timeout=10, catch_response=True) as resp:
            if resp.status_code in (200, 201, 204, 404, 405):
                resp.success()
            elif resp.status_code == 0:
                resp.failure("TCP/Timeout (HTTP 0 during scale event)")
            else:
                resp.failure(f"HTTP {resp.status_code}")



class KubeOptWorkloadShape(LoadTestShape):
    profile_name = os.getenv("KUBEOPT_WORKLOAD_PROFILE", "burst").lower()
    time_scale = float(os.getenv("KUBEOPT_TIME_SCALE", "1.0"))
    peak_users = int(os.getenv("KUBEOPT_PEAK_USERS", "80"))

    PROFILES = {
        "steady": [
            (60, 10, 5),
            (180, 30, 5),
            (660, 50, 10),
            (840, 15, 5),
            (900, 0, 10),
        ],
        "burst": [
            (60, 10, 5),
            (180, 15, 5),
            (540, 80, 40),
            (840, 15, 25),
            (900, 0, 10),
        ],
        "variable": [
            (60, 10, 5),
            (210, 35, 10),
            (360, 15, 10),
            (540, 75, 25),
            (720, 45, 15),
            (840, 20, 10),
            (900, 0, 10),
        ],
    }

    def tick(self):
        run_time = self.get_run_time()
        stages = self.PROFILES.get(self.profile_name, self.PROFILES["burst"])
        scale_factor = self.peak_users / 80.0

        for timestamp_limit, users, spawn_rate in stages:
            scaled_time = timestamp_limit * self.time_scale
            if run_time < scaled_time:
                target_u = max(1, int(round(users * scale_factor))) if users > 0 else 0
                return (target_u, max(1, int(spawn_rate)))

        return None
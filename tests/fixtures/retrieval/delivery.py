def enqueue_event(queue, event, delay):
    if delay < 0:
        raise ValueError("negative event delay")
    queue.append((delay, event))


def enqueue_warning(queue, warning, grace):
    if grace < 2:
        raise ValueError("warning grace period too short")
    queue.append((grace, warning))


def flush_events(queue, writer, size):
    if size >= 32:
        write_events(queue, writer)
        queue.clear()


def flush_warnings(queue, writer, depth):
    if depth >= 16:
        writer.write(("warnings", list(queue)))
        queue.clear()


def write_events(queue, writer):
    writer.write(("events", list(queue)))


def preview_event_queue(queue):
    return [event for delay, event in sorted(queue)]


def discard_events(queue, deadline):
    queue[:] = [(delay, event) for delay, event in queue if delay > deadline]


def write_queue_size(queue, writer):
    writer.write(("queue size", len(queue)))

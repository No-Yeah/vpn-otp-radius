import sys, time, urllib.request
import harness
info = harness.start()
print(info["code"])
try:
    for p in ["/", "/admin/login", "/setup", "/static/app.css", "/static/app.js"]:
        try:
            r = urllib.request.urlopen(info["base"] + p)
            print(p, r.status, len(r.read()))
        except Exception as e:
            print(p, "ERR", e)
finally:
    time.sleep(0.5)
    harness.stop()
    print(open(harness.ROOT + "/web.log").read()[-2000:])
    print(open(harness.ROOT + "/helper.log").read()[-1000:])

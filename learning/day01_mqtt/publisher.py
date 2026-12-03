# Day 1: MQTT Publisher
# TODO: 自己写代码，参考 README.md 第 5 节
import json
import paho.mqtt.client as mqtt

def on_message(client,userdata,msg):
    data=json.loads(msg.payload)
    print(f"[{msg.topic}] {data}")


client=mqtt.Client(mqtt.CallbackeAPIV)
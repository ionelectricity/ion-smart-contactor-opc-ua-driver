"""An OPC UA server for the iON Smart Relay.

It reads one relay on the local network through the ion-lan package, and gives OPC UA clients its measurements per
channel, its relay groups with methods to switch them and set their mode, and the relay's event logs, with history.
"""

__version__ = "0.1.0"

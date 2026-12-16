from rclpy.node import Node
from rclpy.task import Future
from turtlebot3_msgs.msg import Sound as SoundMessage
from turtlebot3_msgs.srv import Sound as SoundService

SOUND_DURATION_SECONDS = {
    SoundMessage.ON: 2.7,
    SoundMessage.OFF: 2.7,
    SoundMessage.LOW_BATTERY: 6.0,
    SoundMessage.ERROR: 3.6,
}
COMMAND_SOUNDS = {
    "stop": (SoundMessage.ON, SoundMessage.ERROR),
    "forward": (SoundMessage.ON,),
    "backward": (SoundMessage.OFF,),
    "left": (SoundMessage.LOW_BATTERY,),
    "right": (SoundMessage.ERROR,),
}


class SoundFeedback:
    def __init__(self, node: Node) -> None:
        self.node = node
        self.sound_client = node.create_client(SoundService, "sound")
        self.timer = node.create_timer(0.1, self.on_timer)
        self.sound_sequence: tuple[int, ...] = ()
        self.sound_index = 0
        self.next_sound_time = 0.0

    def play(self, command: str) -> None:
        sequence = COMMAND_SOUNDS.get(command)
        if sequence is None:
            self.node.get_logger().error(
                f"No sound is configured for command: {command}"
            )
            return

        self.sound_sequence = sequence
        self.sound_index = 0
        self.play_next_sound()

    def on_timer(self) -> None:
        if self.sound_sequence and self.now_seconds() >= self.next_sound_time:
            self.play_next_sound()

    def play_next_sound(self) -> None:
        if not self.sound_client.service_is_ready():
            self.node.get_logger().error("OpenCR sound service is not available.")
            self.sound_sequence = ()
            return

        sound_value = self.sound_sequence[self.sound_index]
        request = SoundService.Request()
        request.value = sound_value
        future = self.sound_client.call_async(request)
        future.add_done_callback(self.on_sound_response)

        self.sound_index += 1
        if self.sound_index == len(self.sound_sequence):
            self.sound_sequence = ()
            return

        self.next_sound_time = (
            self.now_seconds() + SOUND_DURATION_SECONDS[sound_value] + 0.2
        )

    def on_sound_response(self, future: Future) -> None:
        error = future.exception()
        if error is not None:
            self.node.get_logger().error(f"OpenCR sound request failed: {error}")
            return

        response = future.result()
        if not response.success:
            self.node.get_logger().error(
                f"OpenCR rejected sound request: {response.message}"
            )

    def now_seconds(self) -> float:
        return self.node.get_clock().now().nanoseconds / 1e9

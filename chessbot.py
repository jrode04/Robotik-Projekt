import re
import math
import threading
import time

import numpy as np
import matplotlib.pyplot as plt

from matplotlib.widgets import TextBox, Button
from matplotlib.patches import Rectangle
from scipy.ndimage import distance_transform_edt

import rclpy

from rclpy.node import Node
from rclpy.action import ActionClient

from rclpy.qos import (
    QoSProfile,
    ReliabilityPolicy,
    DurabilityPolicy
)

from nav_msgs.msg import OccupancyGrid
from geometry_msgs.msg import PoseWithCovarianceStamped, PoseStamped
from nav2_msgs.action import NavigateToPose


# ============================================================
# EINSTELLUNGEN
# ============================================================

BOARD_SIZE = 8

# Mindestabstand zu bekannten Hindernissen
# Konservativer Startwert für den TurtleBot Burger
SAFETY_DISTANCE = 0.01

# Belegungsgrenze der SLAM-Karte
OCCUPIED_THRESHOLD = 50

MAP_TOPIC = "/map"
POSE_TOPIC = "/amcl_pose"
NAVIGATION_ACTION = "/navigate_to_pose"


# ============================================================
# ROS 2 NAVIGATION
# ============================================================

class ChessBot(Node):

    def __init__(self):

        super().__init__("chessbot_controller")

        self.map_data = None
        self.robot_position = None

        self.navigation_status = "Warte auf Karte ..."
        self.goal_active = False

        self.goal_handle = None

        self.lock = threading.Lock()

        # Karte abonnieren
        map_qos = QoSProfile(
            depth=1,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL
        )

        self.map_subscription = self.create_subscription(
            OccupancyGrid,
            MAP_TOPIC,
            self.map_callback,
            map_qos
        )

        # Roboterposition abonnieren
        self.pose_subscription = self.create_subscription(
            PoseWithCovarianceStamped,
            POSE_TOPIC,
            self.pose_callback,
            10
        )

        # Nav2 Action Client
        self.nav_client = ActionClient(
            self,
            NavigateToPose,
            NAVIGATION_ACTION
        )

        self.get_logger().info("ChessBot gestartet")

    # --------------------------------------------------------
    # KARTE EMPFANGEN
    # --------------------------------------------------------

    def map_callback(self, msg):

        with self.lock:
            self.map_data = msg

    # --------------------------------------------------------
    # ROBOTERPOSITION EMPFANGEN
    # --------------------------------------------------------

    def pose_callback(self, msg):

        with self.lock:

            self.robot_position = (
                msg.pose.pose.position.x,
                msg.pose.pose.position.y
            )

    # --------------------------------------------------------
    # NAVIGATION STARTEN
    # --------------------------------------------------------

    def navigate(self, x, y, field):

        with self.lock:

            if self.goal_active:
                self.navigation_status = (
                    "Es läuft bereits eine Navigation!"
                )
                return

            self.goal_active = True
            self.navigation_status = f"Fahre zu {field} ..."

        self.get_logger().info(
            f"Navigationsziel: {field} ({x:.2f}, {y:.2f})"
        )

        if not self.nav_client.wait_for_server(
            timeout_sec=3.0
        ):

            with self.lock:
                self.goal_active = False
                self.navigation_status = (
                    "Nav2 Action Server nicht erreichbar!"
                )

            return

        goal = NavigateToPose.Goal()

        goal.pose = PoseStamped()

        goal.pose.header.frame_id = "map"
        goal.pose.header.stamp = self.get_clock().now().to_msg()

        goal.pose.pose.position.x = float(x)
        goal.pose.pose.position.y = float(y)
        goal.pose.pose.position.z = 0.0

        # Roboter soll zunächst in Richtung 0 Grad schauen
        goal.pose.pose.orientation.x = 0.0
        goal.pose.pose.orientation.y = 0.0
        goal.pose.pose.orientation.z = 0.0
        goal.pose.pose.orientation.w = 1.0

        future = self.nav_client.send_goal_async(goal)

        future.add_done_callback(self.goal_response_callback)

    # --------------------------------------------------------
    # NAVIGATION ANGENOMMEN?
    # --------------------------------------------------------

    def goal_response_callback(self, future):

        try:
            goal_handle = future.result()

        except Exception as e:

            with self.lock:
                self.goal_active = False
                self.navigation_status = f"Fehler: {e}"

            return

        if not goal_handle.accepted:

            with self.lock:
                self.goal_active = False
                self.navigation_status = "Ziel abgelehnt!"

            return

        self.goal_handle = goal_handle

        with self.lock:
            self.navigation_status = "Roboter fährt ..."

        result_future = goal_handle.get_result_async()

        result_future.add_done_callback(
            self.navigation_result_callback
        )

    # --------------------------------------------------------
    # NAVIGATION ABGESCHLOSSEN
    # --------------------------------------------------------

    def navigation_result_callback(self, future):

        try:
            result = future.result()

            status = result.status

            # ROS Action Status:
            # 4 = SUCCEEDED
            # 5 = CANCELED
            # 6 = ABORTED

            with self.lock:

                if status == 4:
                    self.navigation_status = "Ziel erreicht!"

                elif status == 5:
                    self.navigation_status = "Navigation abgebrochen!"

                else:
                    self.navigation_status = (
                        f"Navigation fehlgeschlagen (Status {status})"
                    )

                self.goal_active = False
                self.goal_handle = None

        except Exception as e:

            with self.lock:
                self.goal_active = False
                self.navigation_status = f"Fehler: {e}"


# ============================================================
# SCHACHBRETT UND KARTENVERARBEITUNG
# ============================================================

class ChessBoard:

    def __init__(self, ros_node):

        self.node = ros_node

        self.map = None

        self.width = 0
        self.height = 0

        self.resolution = 0.0

        self.origin_x = 0.0
        self.origin_y = 0.0

        self.board_x = 0.0
        self.board_y = 0.0

        self.square_size = 0.0

        self.clearance = None

        self.selected_field = None
        self.selected_position = None

        self.robot_marker = None
        self.goal_marker = None

        self.setup_map()

    # --------------------------------------------------------
    # KARTE LADEN
    # --------------------------------------------------------

    def setup_map(self):

        print("Warte auf SLAM-Karte ...")

        while rclpy.ok():

            with self.node.lock:
                msg = self.node.map_data

            if msg is not None:
                break

            time.sleep(0.2)

        self.width = msg.info.width
        self.height = msg.info.height

        self.resolution = msg.info.resolution

        self.origin_x = msg.info.origin.position.x
        self.origin_y = msg.info.origin.position.y

        # Rotation der Karte bestimmen
        q = msg.info.origin.orientation

        map_yaw = math.atan2(
            2.0 * (q.w * q.z + q.x * q.y),
            1.0 - 2.0 * (q.y**2 + q.z**2)
        )

        if abs(map_yaw) > 0.001:
            raise RuntimeError(
                "Diese erste GUI-Version unterstützt nur "
                "Karten ohne gedrehten Ursprung."
            )

        self.map = np.array(
            msg.data,
            dtype=np.int16
        ).reshape(
            (self.height, self.width)
        )

        map_width_m = self.width * self.resolution
        map_height_m = self.height * self.resolution

        print("\nKarte geladen!")
        print(f"Breite: {map_width_m:.2f} m")
        print(f"Höhe: {map_height_m:.2f} m")

        # ----------------------------------------------------
        # SCHACHBRETT AUTOMATISCH ZENTRIEREN
        # ----------------------------------------------------

        # Quadratisches Brett, maximal so groß wie die Karte
        board_length = min(map_width_m, map_height_m)

        self.square_size = board_length / BOARD_SIZE

        self.board_x = (
            self.origin_x +
            (map_width_m - board_length) / 2
        )

        self.board_y = (
            self.origin_y +
            (map_height_m - board_length) / 2
        )

        print(f"Feldgröße: {self.square_size:.3f} m")

        # ----------------------------------------------------
        # SICHERHEITSMATRIX ERSTELLEN
        # ----------------------------------------------------

        # Nur bekannte, freie Zellen gelten als befahrbar.
        free = (
            (self.map >= 0) &
            (self.map < OCCUPIED_THRESHOLD)
        )

        # Kartenrand ebenfalls als Hindernis behandeln
        padded_free = np.pad(
            free,
            pad_width=1,
            mode="constant",
            constant_values=False
        )

        # Abstand jeder freien Zelle zum nächsten
        # unbekannten oder belegten Bereich berechnen.
        self.clearance = distance_transform_edt(
            padded_free,
            sampling=self.resolution
        )[1:-1, 1:-1]

        print("Sicherheitsmatrix erstellt.")

    # --------------------------------------------------------
    # SCHACHFELD IN WELTKOORDINATEN UMRECHNEN
    # --------------------------------------------------------

    def get_position(self, field):

        field = field.upper().strip()

        match = re.fullmatch(r"([A-H])([1-8])", field)

        if not match:
            return None

        column = ord(match.group(1)) - ord("A")
        row = int(match.group(2)) - 1

        x = self.board_x + (
            column + 0.5
        ) * self.square_size

        y = self.board_y + (
            row + 0.5
        ) * self.square_size

        return x, y

    # --------------------------------------------------------
    # SICHERHEITSPRÜFUNG
    # --------------------------------------------------------

    def is_safe(self, x, y):

        # Weltkoordinaten in Pixelkoordinaten umrechnen
        px = int(
            (x - self.origin_x) / self.resolution
        )

        py = int(
            (y - self.origin_y) / self.resolution
        )

        # Liegt das Ziel überhaupt auf der Karte?
        if not (
            0 <= px < self.width and
            0 <= py < self.height
        ):
            return False, "Ziel liegt außerhalb der Karte!"

        value = self.map[py, px]

        # Unbekannte oder belegte Bereiche ablehnen
        if value < 0:
            return False, "Ziel liegt in unbekanntem Bereich!"

        if value >= OCCUPIED_THRESHOLD:
            return False, "Ziel liegt auf einem Hindernis!"

        distance = self.clearance[py, px]

        if distance < SAFETY_DISTANCE:
            return False, (
                f"Zu nah an einem Hindernis! "
                f"Abstand: {distance:.2f} m"
            )

        return True, "Zielfeld ist ausreichend frei."

    # --------------------------------------------------------
    # ZIEL VERARBEITEN
    # --------------------------------------------------------

    def send_field(self, text):

        # Unterstützt:
        # E4
        # gehe zu E4
        # fahre nach E4

        match = re.search(
            r"\b([A-Ha-h][1-8])\b",
            text
        )

        if not match:
            self.status_text.set_text(
                "Ungültige Eingabe! Beispiel: E4"
            )
            self.fig.canvas.draw_idle()
            return

        field = match.group(1).upper()

        position = self.get_position(field)

        x, y = position

        # Sicherheit prüfen
        safe, message = self.is_safe(x, y)

        if not safe:

            self.status_text.set_text(
                f"{field}: NICHT FREIGEGEBEN – {message}"
            )

            print(f"ABGELEHNT: {field} – {message}")

            self.fig.canvas.draw_idle()
            return

        # Prüfen, ob bereits navigiert wird
        with self.node.lock:
            active = self.node.goal_active

        if active:
            self.status_text.set_text(
                "Es läuft bereits eine Navigation!"
            )
            self.fig.canvas.draw_idle()
            return

        self.selected_field = field
        self.selected_position = (x, y)

        self.goal_marker.set_data(
            [x],
            [y]
        )

        self.goal_marker.set_visible(True)

        self.status_text.set_text(
            f"Ziel {field} freigegeben. Navigation wird gestartet ..."
        )

        self.fig.canvas.draw_idle()

        print(f"\nZielfeld: {field}")
        print(f"X: {x:.3f} m")
        print(f"Y: {y:.3f} m")

        self.node.navigate(x, y, field)

    # --------------------------------------------------------
    # GUI ERSTELLEN
    # --------------------------------------------------------

    def create_gui(self):

        plt.ion()

        self.fig = plt.figure(
            figsize=(11, 8)
        )

        self.fig.canvas.manager.set_window_title(
            "TurtleBot Chess Navigation"
        )

        self.ax = self.fig.add_axes(
            [0.08, 0.25, 0.84, 0.68]
        )

        # ----------------------------------------------------
        # KARTE DARSTELLEN
        # ----------------------------------------------------

        # Belegung:
        # Schwarz = Hindernis
        # Weiß = frei
        # Grau = unbekannt

        image = np.zeros(
            (self.height, self.width, 3)
        )

        image[self.map == -1] = [0.65, 0.65, 0.65]

        image[
            (self.map >= 0) &
            (self.map < OCCUPIED_THRESHOLD)
        ] = [1.0, 1.0, 1.0]

        image[
            self.map >= OCCUPIED_THRESHOLD
        ] = [0.1, 0.1, 0.1]

        map_width_m = self.width * self.resolution
        map_height_m = self.height * self.resolution

        self.ax.imshow(
            image,
            origin="lower",
            extent=[
                self.origin_x,
                self.origin_x + map_width_m,
                self.origin_y,
                self.origin_y + map_height_m
            ]
        )

        # ----------------------------------------------------
        # SCHACHBRETT ZEICHNEN
        # ----------------------------------------------------

        for row in range(BOARD_SIZE):

            for col in range(BOARD_SIZE):

                x = (
                    self.board_x +
                    col * self.square_size
                )

                y = (
                    self.board_y +
                    row * self.square_size
                )

                # Abwechselnde Farben
                color = (
                    (0.2, 0.6, 0.9, 0.12)
                    if (row + col) % 2 == 0
                    else (0.9, 0.7, 0.2, 0.12)
                )

                rect = Rectangle(
                    (x, y),
                    self.square_size,
                    self.square_size,
                    facecolor=color,
                    edgecolor="blue",
                    linewidth=1.0
                )

                self.ax.add_patch(rect)

                # Feldbezeichnung
                field = (
                    chr(ord("A") + col) +
                    str(row + 1)
                )

                self.ax.text(
                    x + self.square_size / 2,
                    y + self.square_size / 2,
                    field,
                    color="red",
                    fontsize=9,
                    ha="center",
                    va="center",
                    fontweight="bold"
                )

        # ----------------------------------------------------
        # ROBOTERPOSITION
        # ----------------------------------------------------

        self.robot_marker, = self.ax.plot(
            [],
            [],
            "go",
            markersize=13,
            label="TurtleBot"
        )

        # ----------------------------------------------------
        # NAVIGATIONSZIEL
        # ----------------------------------------------------

        self.goal_marker, = self.ax.plot(
            [],
            [],
            "r*",
            markersize=18,
            label="Ziel"
        )

        self.goal_marker.set_visible(False)

        self.ax.set_title(
            "TurtleBot – Schachbrettnavigation"
        )

        self.ax.set_xlabel("X [Meter]")
        self.ax.set_ylabel("Y [Meter]")

        self.ax.legend(loc="upper right")

        self.ax.set_aspect("equal")

        # ----------------------------------------------------
        # TEXTEINGABE
        # ----------------------------------------------------

        input_ax = self.fig.add_axes(
            [0.15, 0.12, 0.45, 0.055]
        )

        self.text_box = TextBox(
            input_ax,
            "Ziel:",
            initial=""
        )

        self.text_box.on_submit(
            self.send_field
        )

        # ----------------------------------------------------
        # BUTTON
        # ----------------------------------------------------

        button_ax = self.fig.add_axes(
            [0.65, 0.12, 0.18, 0.055]
        )

        self.button = Button(
            button_ax,
            "Losfahren"
        )

        self.button.on_clicked(
            lambda event: self.send_field(
                self.text_box.text
            )
        )

        # ----------------------------------------------------
        # STATUSANZEIGE
        # ----------------------------------------------------

        self.status_text = self.fig.text(
            0.15,
            0.055,
            "Warte auf Eingabe ...",
            fontsize=11
        )

        # ----------------------------------------------------
        # LIVE UPDATE
        # ----------------------------------------------------

        self.fig.canvas.mpl_connect(
            "close_event",
            self.close_gui
        )

        self.fig.canvas.new_timer(
            interval=300
        )

        self.timer = self.fig.canvas.new_timer(
            interval=300
        )

        self.timer.add_callback(
            self.update_gui
        )

        self.timer.start()

        plt.show(block=True)

    # --------------------------------------------------------
    # GUI LIVE AKTUALISIEREN
    # --------------------------------------------------------

    def update_gui(self):

        with self.node.lock:

            robot_position = self.node.robot_position

            status = self.node.navigation_status

        if robot_position is not None:

            x, y = robot_position

            self.robot_marker.set_data(
                [x],
                [y]
            )

        if status == "Ziel erreicht!":

            status = (
                f"Ziel {self.selected_field} erreicht!"
            )

        self.status_text.set_text(status)

        self.fig.canvas.draw_idle()

        return True

    # --------------------------------------------------------
    # GUI SCHLIESSEN
    # --------------------------------------------------------

    def close_gui(self, event):

        print("GUI geschlossen.")


# ============================================================
# HAUPTPROGRAMM
# ============================================================

def main():

    rclpy.init()

    node = ChessBot()

    # ROS unabhängig von der GUI ausführen
    executor_thread = threading.Thread(
        target=rclpy.spin,
        args=(node,),
        daemon=True
    )

    executor_thread.start()

    try:

        board = ChessBoard(node)

        board.create_gui()

    except KeyboardInterrupt:

        pass

    except Exception as e:

        print("Fehler:", e)

    finally:

        node.destroy_node()

        rclpy.shutdown()

        print("ChessBot beendet.")


if __name__ == "__main__":
    main()

